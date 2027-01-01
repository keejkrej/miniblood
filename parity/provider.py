"""A scripted OpenAI Chat Completions server. No passthrough or external calls."""

import json
import re
import select
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from cases import KEY, WRITE_CONTENT, Case, Step
from observe import strict_json

USAGE = {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15,
         "prompt_tokens_details": {"cached_tokens": 3}}
MARKERS = ("REPLACEMENT_MARKER", "APPENDED_MARKER", "PROJECT_INSTRUCTIONS_MARKER",
           "ATTACHMENT_BODY_MARKER")


def tool_call(name, workspace):
    demo = str(workspace / "demo.txt")
    args = {
        "read": {"path": demo},
        "write": {"path": str(workspace / "generated.txt"), "content": WRITE_CONTENT},
        "edit": {"file_path": demo, "old_string": "LOCAL_READ_MARKER", "new_string": "EDITED"},
        "glob": {"pattern": "*.txt"},
        "grep": {"pattern": "LOCAL_READ_MARKER", "path": str(workspace)},
        "bash": {"command": "printf 'PARITY_COMMAND_OK\\n'"},
    }[name]
    return {"id": "call_" + name, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, separators=(",", ":"))}}


def completion(model, answer, tool, stream, include_usage):
    base = {"id": "chat-fixture", "created": 1, "model": model}
    message = {"role": "assistant"}
    if tool:
        message["tool_calls"] = [{"index": 0, **tool} if stream else tool]
    else:
        message["content"] = answer
    reason = "tool_calls" if tool else "stop"
    if not stream:
        return "application/json", json.dumps({
            **base, "object": "chat.completion", "usage": USAGE,
            "choices": [{"index": 0, "message": message, "finish_reason": reason}],
        })
    # Single content delta makes the number of observable text updates deterministic.
    chunks = []
    for delta, finish in ((message, None), ({}, reason)):
        chunk = {**base, "object": "chat.completion.chunk",
                 "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        if finish and include_usage:
            chunk["usage"] = USAGE
        chunks.append("data: " + json.dumps(chunk) + "\n\n")
    return "text/event-stream", "".join(chunks) + "data: [DONE]\n\n"


def text_parts(content):
    if isinstance(content, list):
        return "".join(part["text"] for part in content if part.get("type") == "text")
    return content or ""


def review_contexts(text, role):
    """Keep the upstream manifest. A filename in prose cannot stand in for a range."""
    for raw in re.findall(r"<review-context>(.*?)</review-context>", text, flags=re.DOTALL):
        try:
            manifest = strict_json(raw)
        except ValueError:
            # Keep answering the CLI so the report also shows its final review output.
            manifest = {"invalidReviewContext": True}
        if isinstance(manifest, dict):
            run = manifest.get("reviewRunId")
            if isinstance(run, str) and run.strip():
                manifest["reviewRunId"] = "<reviewRunId>"
        yield {"role": role, "manifest": manifest}


def conversation(messages, review):
    """Preserve the task, tool results and turn order without stock runtime prose."""
    turns, instructions, manifests = [], [], []
    for message in messages:
        role = message["role"]
        text = text_parts(message.get("content"))
        if role in ("system", "developer", "user"):
            instructions.extend((role, m.group()) for m in re.finditer("|".join(MARKERS), text))
            if "notes.txt" in text:
                instructions.append((role, "notes.txt"))
            if review:
                manifests.extend(review_contexts(text, role))
        if role in ("system", "developer"):
            continue
        if role == "user":
            # 0.9.4 prepends contextual reminders, sometimes as a separate user turn.
            while text.startswith("<system-reminder>") and "</system-reminder>" in text:
                reminder, _, text = text.partition("</system-reminder>")
                if not any(t in reminder for t in ("<agent-context>", "<deferred-tool-catalog>",
                                                  "<code-review-instructions>", "<attachment ",
                                                  "PTC is enabled", "Execution time remaining")):
                    raise ValueError("unrecognized system reminder")
                text = text.removeprefix("\n\n")
            if not text and text_parts(message.get("content")).startswith("<system-reminder>"):
                continue
        turn = {"role": role, "text": text}
        if "tool_call_id" in message:
            turn["toolCallId"] = message["tool_call_id"]
        if message.get("tool_calls"):
            turn["toolCalls"] = [
                {"id": t["id"], "type": t["type"], "name": t["function"]["name"],
                 "arguments": strict_json(t["function"]["arguments"])}
                for t in message["tool_calls"]
            ]
        turns.append(turn)
    return turns, [list(item) for item in instructions], manifests


@dataclass(frozen=True)
class Invocation:
    """Bind the script and buffers once, before any worker starts reading."""
    case: Case
    step: Step
    workspace: Path
    calls: list = field(default_factory=list)
    estimates: list = field(default_factory=list)
    wire: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    lock: object = field(default_factory=threading.Lock)


class Handler(BaseHTTPRequestHandler):
    def __init__(self, request, address, server, invocation):
        self.invocation = invocation
        super().__init__(request, address, server)

    def log_message(self, *args):
        pass

    def log_error(self, *args):
        self.invocation.errors.append("HTTP request timed out or failed")

    def send(self, code, mime, body):
        payload = body.encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            # Closing the CLI may cancel a background input-token estimate.
            pass

    def do_POST(self):
        state = self.invocation
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 4 * 1024 * 1024:
                raise ValueError("missing or excessive request body")
            payload = self.rfile.read(size)
            if len(payload) != size:
                raise ValueError("truncated request body")
            body = strict_json(payload)
            if self.headers.get("Authorization") != "Bearer " + KEY:
                raise ValueError("wrong or missing fixture Authorization header")
            if self.path == "/v1/responses/input_tokens":
                state.estimates.append(body["model"])
                self.send(200, "application/json", '{"input_tokens":7}')
                return
            if self.path != "/v1/chat/completions":
                raise ValueError("unexpected provider path")
            stream = body.get("stream", False)
            if type(stream) is not bool:
                raise ValueError("stream must be boolean")
            case, step = state.case, state.step
            turns, instructions, manifests = conversation(body["messages"], case.git)
            tools = {t["function"]["name"]: t["function"].get("parameters", {})
                     for t in body.get("tools", [])}
            if len(tools) != len(body.get("tools", [])):
                raise ValueError("duplicate tool names")
            if "max_completion_tokens" in body and "max_tokens" in body:
                cap, legacy = body["max_completion_tokens"], body["max_tokens"]
                if type(cap) is not type(legacy) or cap != legacy:
                    raise ValueError("conflicting token caps in max_completion_tokens and max_tokens")
            call = {"route": "POST " + self.path, "auth": "fixture-bearer", "model": body["model"],
                    "stream": stream, "messages": turns, "context": instructions,
                    "maxTokens": body.get("max_completion_tokens", body.get("max_tokens"))}
            for field in ("response_format", "reasoning_effort", "store", "stream_options"):
                if field in body:
                    call[field] = body[field]
            if case.git:
                call["review"] = manifests
            if step.tool or "--mode" in step.args:
                call["offered"] = step.tool in tools if step.tool else sorted(tools)
            if step.tool in tools:
                call["required"] = sorted(tools[step.tool].get("required", []))
            if case.name == "exec.json":
                call["catalog"] = sorted(tools)
            with state.lock:
                first = not state.calls
                state.calls.append(call)
                state.wire.append({"tools": sorted(tools), "fields": sorted(body)})
            if step.reject:
                self.send(401, "application/json", '{"error":{"message":"Fixture rejection"}}')
                return
            tool = None
            if step.tool and first:
                tool = tool_call(step.tool, state.workspace)
            options = body.get("stream_options")
            include_usage = isinstance(options, dict) and options.get("include_usage") is True
            self.send(200, *completion(body["model"], step.answer, tool, stream, include_usage))
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            state.errors.append(f"invalid provider request: {error}")
            self.send(400, "application/json", '{"error":{"message":"Bad fixture request"}}')

    def send_error(self, code, *args):
        self.invocation.errors.append(f"unexpected HTTP method or framing ({code})")
        self.send(code, "application/json", "{}")


class Provider(HTTPServer):
    """One stable URL per case, one bounded group of handlers per process."""
    timeout = 0  # handle_request() only drains already queued connections.
    read_timeout = 2
    drain_timeout = 1
    max_requests = 64

    def __init__(self, case, workspace):
        super().__init__(("127.0.0.1", 0), Handler)
        self.case, self.workspace = case, workspace
        self.base = f"http://127.0.0.1:{self.server_port}/v1"

    def process_request(self, request, address):
        if len(self.workers) >= self.max_requests:
            self.current.errors.append("too many requests in one invocation")
            self.shutdown_request(request)
            return
        request.settimeout(self.read_timeout)
        worker = threading.Thread(target=self.respond, args=(request, address, self.current),
                                  daemon=True)
        self.workers.append((worker, request))
        worker.start()

    def respond(self, request, address, invocation):
        try:
            Handler(request, address, self, invocation)
        except Exception as error:
            invocation.errors.append(f"provider handler failed: {error}")
        finally:
            self.shutdown_request(request)

    @contextmanager
    def invocation(self, step):
        if select.select([self], [], [], 0)[0]:
            raise RuntimeError("provider connection between invocations")
        self.current = Invocation(self.case, step, self.workspace)
        self.workers = []
        listener = threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True)
        listener.start()
        try:
            yield self.current
        finally:
            self.shutdown()
            listener.join()
            self.drain()

    def drain(self):
        deadline = time.monotonic() + self.drain_timeout
        queued = 0
        while True:
            # A client can exit immediately after sending, before accept() runs.
            while select.select([self], [], [], 0)[0]:
                queued += 1
                if queued > self.max_requests:
                    raise RuntimeError("excess queued provider requests")
                self.handle_request()
            active = [(worker, sock) for worker, sock in self.workers if worker.is_alive()]
            if not active:
                return
            remaining = deadline - time.monotonic()
            if remaining > 0:
                active[0][0].join(remaining)
                continue
            self.current.errors.append("provider request did not finish in time")
            for worker, request in active:
                try:
                    request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # The worker may have finished between the check and shutdown.
            for worker, _ in active:
                worker.join(0.25)
                if worker.is_alive():
                    raise RuntimeError("could not drain provider handler")
