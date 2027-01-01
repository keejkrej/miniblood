"""Independent sanity checks for official recordings, before any candidate comparison."""

import json
import re
from pathlib import PurePosixPath

from cases import KEY, READ_CONTENT, WRITE_CONTENT
from observe import strict_json


TOOL_RESULTS = {
    "read": "     1→" + READ_CONTENT,
    "write": f"Successfully wrote {len(WRITE_CONTENT.encode())} bytes to <scratch>/workspace/generated.txt",
    "edit": "Successfully replaced 1 block(s) in <scratch>/workspace/demo.txt.",
    "glob": "demo.txt",
    "grep": "Found 1 files\ndemo.txt",
    "bash": "PARITY_COMMAND_OK\n",
}


def expected_files(name, step):
    if step.exit:
        return {}
    if "-o" in step.args:
        cwd = step.args[step.args.index("--cwd") + 1] if "--cwd" in step.args else "."
        path = PurePosixPath(cwd) / step.args[step.args.index("-o") + 1]
        answer = {
            "review.pass": "Reviewed the changes.",
            "review.finding": "One issue.\n\n[P2] Review marker\ndemo.txt:1 (new)\nDescribe the change.",
        }.get(name, step.answer)
        return {str(path): answer}
    if name == "tool.write":
        return {"generated.txt": WRITE_CONTENT}
    if name == "tool.edit":
        return {"demo.txt": "EDITED\n"}
    return {}


def check_review(name, call):
    reviews = call["review"]
    if len(reviews) != 1 or reviews[0]["role"] != "user":
        raise ValueError(f"{name}: expected one review manifest in the user turn")
    context = reviews[0]["manifest"]
    if context.get("revisionStatus") != "available" or context.get("reviewRunId") != "<reviewRunId>":
        raise ValueError(f"{name}: incomplete revision data")
    statuses = {"demo.txt": "modified", "staged.txt": "added", "untracked.txt": "added"}
    if name == "review.ranges":
        statuses["removed.txt"] = "deleted"
    files = context["changedFiles"]
    if len(files) != len(statuses) or {f["path"]: f["status"] for f in files} != statuses:
        raise ValueError(f"{name}: wrong changed files or Git status")
    for item in files:
        if not item["ranges"] or any(line["startLine"] < 1 or line["endLine"] < line["startLine"]
                                     for line in item["ranges"]):
            raise ValueError(f"{name}: missing or invalid line ranges")


def check_calls(case, step, calls):
    name = case.name
    for call in calls:
        if call["route"] != "POST /v1/chat/completions" or call["auth"] != "fixture-bearer":
            raise ValueError(f"{name}: wrong route or authentication")
        if call["stream"] is not (step.args[0] == "exec"):
            raise ValueError(f"{name}: wrong response transport")
        if call["stream"] and case.config != "compat":
            if call.get("store") is not False or call.get("stream_options", {}).get("include_usage") is not True:
                raise ValueError(f"{name}: missing storage or usage choice")
        elif "store" in call or "stream_options" in call:
            raise ValueError(f"{name}: unexpected optional Chat fields")
        if case.git:
            check_review(name, call)
    if step.tool and step.calls == 2:
        message = calls[1]["messages"][-1]
        if (calls[0].get("offered") is not True or message.get("role") != "tool"
                or message.get("toolCallId") != "call_" + step.tool
                or message.get("text") != TOOL_RESULTS[step.tool]):
            raise ValueError(f"{name}: expected a successful {step.tool} result")


def check_result(case, step, output):
    name = case.name
    if isinstance(output, list):
        if not output or output[-1]["type"] != "exec.completed":
            raise ValueError(f"{name}: missing terminal JSONL event")
        result = output[-1]["result"]
    else:
        result = output
    if result.get("type") != "exec.result" or result.get("status") != step.status:
        raise ValueError(f"{name}: wrong result status")
    if step.status == "succeeded":
        answer = result["output"]
        if case.git:
            verdict = "needs_changes" if name == "review.finding" else "pass"
            if answer["verdict"] != verdict or len(answer["findings"]) != int(verdict == "needs_changes"):
                raise ValueError(f"{name}: unexpected review outcome")
        elif name == "tool.lightweight":
            if "unavailable in lightweight mode" not in answer:
                raise ValueError(f"{name}: unoffered tool was not rejected")
        elif answer != (strict_json(step.answer) if "--output-schema" in step.args else step.answer):
            raise ValueError(f"{name}: wrong scripted answer")
    elif "output" in result:
        raise ValueError(f"{name}: failed result contains an answer")
    if step.status == "failed":
        error = result["error"]
        if error["category"] != "runtime" or not error["message"]:
            raise ValueError(f"{name}: missing runtime diagnostic")
        if step.reject:
            if ("401" not in error["message"] or "usage" in result
                    or result["usageSource"] != "unavailable" or result["usageIncomplete"] is not True):
                raise ValueError(f"{name}: wrong authentication failure or charged usage")
            return
        if error["code"] != "STRUCTURED_OUTPUT_INVALID":
            raise ValueError(f"{name}: wrong validation failure")
    # Each successful reply reports 11 prompt tokens (3 cached) and 4 completion
    # tokens. A schema failure still consumed the entire response.
    n = step.calls
    expected = {"inputTokens": 8 * n, "cacheReadTokens": 3 * n, "outputTokens": 4 * n,
                "totalTokens": 15 * n}
    if case.config == "compat":
        expected = {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}
    if (result["usage"] != expected or result["usageSource"] != "completed_responses"
            or result["usageIncomplete"] is not (step.status == "limit_exceeded")
            or result["usageTotalIncludesCacheRead"] is not True):
        raise ValueError(f"{name}: incorrect usage accounting")


def validate_reference(case, steps):
    name = case.name
    if len(steps) != len(case.steps):
        raise ValueError(f"{name}: wrong number of invocations")
    for step, result in zip(case.steps, steps):
        output, error = result["stdout"], result["stderr"]
        if result["exit"] != step.exit or len(result["calls"]) != step.calls:
            raise ValueError(f"{name}: unexpected exit or provider call count")
        if step.exit:
            diagnostic = error.get("diagnostic") if isinstance(error, dict) else error
            if not isinstance(diagnostic, str) or not diagnostic.strip():
                raise ValueError(f"{name}: missing diagnostic")
            if step.args[0] == "provider":
                prefix = "Provider connection test failed."
            elif step.exit == 1:
                prefix = "error: "
                if not isinstance(error, dict) or not error["help"]["usage"].startswith("Usage: mcode exec "):
                    raise ValueError(f"{name}: missing CLI usage on argument error")
            else:
                prefix = "mcode exec " + (step.status or "failed") + ":"
            if not diagnostic.startswith(prefix):
                raise ValueError(f"{name}: wrong diagnostic status")
            if not step.status and output:
                raise ValueError(f"{name}: expected no stdout on setup failure")
        elif error or not output:
            raise ValueError(f"{name}: successful reference had stderr or no output")
        if result["files"] != expected_files(name, step):
            raise ValueError(f"{name}: incorrect workspace effects")
        check_calls(case, step, result["calls"])
        if step.status:
            check_result(case, step, output)
        elif step.calls and not step.exit and step.args[0] == "exec" and output != step.answer + "\n":
            raise ValueError(f"{name}: incorrect text output")
    if name == "version" and steps[0]["stdout"] != "0.9.4\n":
        raise ValueError("unexpected upstream version")
    encoded = json.dumps(steps)
    if KEY in encoded or re.search(r"/(?:tmp|home|Users)/|127\.0\.0\.1:\d+|mvs_[0-9a-f]{24}", encoded):
        raise ValueError(f"{name}: unsafe or machine-specific reference capture")
