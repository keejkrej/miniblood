"""Stable projections of process output and workspace changes."""

import hashlib
import json
import math
import os
import re
import stat


def strict_json(text):
    def pairs(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError("duplicate JSON key")
        return obj

    def reject(value):
        raise ValueError(f"non-JSON number {value}")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=reject)


def help_surface(text):
    """Compare the advertised interface independently of typography and line wrapping."""
    commands = text.partition("\nCommands:\n")[2]
    return {
        "usage": text.partition("\n")[0],
        "options": sorted(set(re.findall(r"(?m)^\s*(?:-\w,\s*)?(--[\w-]+)\b", text))),
        "aliases": sorted(set(re.findall(r"(?m)^\s*(-\w),\s*--", text))),
        "commands": sorted(set(re.findall(r"(?m)^  ([a-z][\w-]*)\b", commands))),
    }


def workspace_tree(root):
    """Do not follow symlinks or read FIFOs. Git's private object store is out of scope."""
    result = {}
    for parent, directories, filenames in os.walk(root):
        if parent == str(root) and ".git" in directories:
            directories.remove(".git")
        for name in sorted(directories + filenames):
            path = root / parent / name
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                value = {"symlink": os.readlink(path)}
            elif stat.S_ISDIR(mode):
                value = {"directory": True}
            elif stat.S_ISREG(mode):
                data = path.read_bytes()
                if len(data) > 65536:
                    value = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
                else:
                    try:
                        value = data.decode()
                    except UnicodeError:
                        value = {"hex": data.hex()}
            else:
                value = {"special": stat.S_IFMT(mode)}
            result[path.relative_to(root).as_posix()] = value
    return result


def file_changes(before, after):
    return {path: after.get(path) for path in sorted(before.keys() | after.keys())
            if before.get(path) != after.get(path)}


def checked_number(number):
    if type(number) not in (int, float) or not math.isfinite(number) or number < 0:
        raise ValueError("invalid clock value")
    return number


class Output:
    """Alias opaque identifiers on first use, preserving identity across processes."""

    def __init__(self):
        self.ids = {}
        self.first_session = None

    def alias(self, obj, key, kind):
        if key not in obj:
            return  # A missing field compares unequal to the reference.
        value = obj[key]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"empty or invalid {key}")
        table = self.ids.setdefault(kind, {})
        obj[key] = table.setdefault(value, f"<{kind}-{len(table) + 1}>")

    def frame(self, obj):
        if self.first_session is None:
            self.first_session = obj.get("sessionId")
        for key in ("runId", "sessionId", "turnId"):
            self.alias(obj, key, key)
        if "durationMs" in obj:
            checked_number(obj["durationMs"])
            obj["durationMs"] = "<duration>"
        item = obj.get("item")
        if item is not None and item.get("type") != "tool_call":
            self.alias(item, "id", "item")
        result = obj.get("output")
        if isinstance(result, dict) and result.get("type") == "review.result":
            for finding in result.get("findings", []):
                self.alias(finding, "id", "finding")
        return obj

    def stream(self, text):
        if not text.endswith("\n"):
            raise ValueError("JSONL requires a final newline")
        events = [strict_json(line) for line in text[:-1].split("\n")]
        last_timestamp = 0
        terminal_duration = None
        for index, event in enumerate(events, 1):
            if type(event.get("sequence")) is not int or event["sequence"] != index:
                raise ValueError("non-contiguous JSONL sequence")
            timestamp = checked_number(event["timestampMs"])
            if timestamp < last_timestamp:
                raise ValueError("JSONL time moved backwards")
            last_timestamp = timestamp
            event["timestampMs"] = "<timestamp>"
            if event["type"] in ("turn.completed", "turn.failed"):
                terminal_duration = event["durationMs"]
            if event["type"] == "exec.completed":
                if terminal_duration != event["result"].get("durationMs"):
                    raise ValueError("inconsistent terminal duration")
                self.frame(event["result"])
            self.frame(event)
        return events

    def parse(self, step, stdout):
        if not stdout:
            return stdout
        if "--help" in step.args or "-h" in step.args:
            return help_surface(stdout)
        if step.args[:2] == ("provider", "list"):
            result = strict_json(stdout)
            for provider in result["providers"]:
                if "configRevision" in provider:
                    if not re.fullmatch("sha256:[0-9a-f]{64}", provider["configRevision"]):
                        raise ValueError("invalid config revision")
                    provider["configRevision"] = "<revision>"
                for model in provider.get("models", []):
                    status = model.get("status", {})
                    if "lastTestedAt" in status:
                        checked_number(status["lastTestedAt"])
                        status["lastTestedAt"] = "<timestamp>"
            return result
        if "--output-format" in step.args:
            fmt = step.args[step.args.index("--output-format") + 1]
            if fmt == "json":
                return self.frame(strict_json(stdout))
            if fmt == "stream-json":
                return self.stream(stdout)
        return stdout
