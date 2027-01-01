"""Offline ACP wire tests. Build mcode, then run python3 tests/test_acp.py."""

import json
import os
from pathlib import Path
import select
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


BIN = Path(os.environ.get("MCODE_BIN", Path(__file__).resolve().parents[1] / "mcode")).resolve()
KEY = "acp-fixture-private-value"
PROVIDER = "custom_provider:fixture/"
IMAGE = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


def reply(rid, **payload):
    return json.dumps({"jsonrpc": "2.0", "id": rid, **payload}).encode() + b"\n"


def decision(rid, choice):
    return reply(rid, result={"outcome": {"outcome": "selected", "optionId": choice}})


def packet(method, params, rid=None):
    value = {"jsonrpc": "2.0", "method": method, "params": params}
    if rid is not None:
        value["id"] = rid
    return json.dumps(value, ensure_ascii=False).encode() + b"\n"


def text(value):
    return {"type": "text", "text": value}


def prompt(sid, *blocks):
    return {"sessionId": sid, "prompt": list(blocks)}


class Provider(BaseHTTPRequestHandler):
    """Serve streamed replies and simulated read/write requests over loopback."""

    def log_message(self, *_):
        pass

    def send_json(self, value, status=200):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_event(self, value):
        self.wfile.write(b"data: " + json.dumps(value).encode() + b"\n\n")
        self.wfile.flush()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        last = body["messages"][-1]
        content = last["content"]
        if content == "wait" or last.get("tool_call_id") == "read-pause-1":
            self.server.waiting.set()
            self.connection.settimeout(8)
            try:
                if not self.connection.recv(1):
                    self.server.disconnected.set()
            except ConnectionResetError:
                self.server.disconnected.set()
            except TimeoutError:
                pass
            return
        if content in ("delayed-write", "delayed-read"):
            self.server.waiting.set()
            if not self.server.release.wait(8):
                return
            content = "write" if content == "delayed-write" else "tools"
        if content == "reject":
            self.send_json({"error": {"message": KEY}}, 401)
            return
        if content == "stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.send_event({"choices": [{"index": 0, "delta": {"content": "first "}}]})
            if not self.server.release.wait(8):
                return
            self.send_event({"choices": [{"index": 0, "delta": {"content": "second"}, "finish_reason": "stop"}],
                             "usage": {"prompt_tokens": 9, "completion_tokens": 2}})
            self.wfile.write(b"data: [DONE]\n\n")
            return
        message = {"role": "assistant", "content": "local answer"}
        reason = "stop"
        if last["role"] == "user" and content == "tools":
            message["content"] = None
            reason = "tool_calls"
            message["tool_calls"] = [
                {"id": "read-1", "type": "function",
                 "function": {"name": "read", "arguments": json.dumps({"path": "hello.txt"})}},
                {"id": "write-2", "type": "function",
                 "function": {"name": "write", "arguments": json.dumps({"path": "blocked.txt", "content": "blocked"})}},
            ]
        calls = {
            "read-target": [("read", {"path": "allowed.txt"})],
            "read-pause": [("read", {"path": "allowed.txt"})],
            "overwrite": [("write", {"path": "allowed.txt", "content": "next\n"})],
            "write": [("write", {"path": "allowed.txt", "content": "old\n"})],
            "edit": [("edit", {"file_path": "allowed.txt", "old_string": "old", "new_string": "new"})],
            "nested-edit": [("edit", {"file_path": "nested/allowed.txt", "old_string": "old", "new_string": "new"})],
            "shell": [("bash", {"command": "touch forbidden.txt"})],
            "outside": [("write", {"path": "../forbidden.txt", "content": "denied"})],
            "twice": [("write", {"path": "allowed.txt", "content": "old\n"}),
                      ("write", {"path": "second.txt", "content": "other"})],
        }
        if last["role"] == "user" and isinstance(content, str) and content in calls:
            message["content"] = None
            reason = "tool_calls"
            message["tool_calls"] = [
                {"id": f"{content}-{index}", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(arguments)}}
                for index, (name, arguments) in enumerate(calls[content], 1)
            ]
        self.send_json({"choices": [{"index": 0, "message": message, "finish_reason": reason}],
                        "usage": {"prompt_tokens": 11, "completion_tokens": 3}})


class AcpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.work = base / "workspace"
        self.data = base / "data"
        self.home = base / "home"
        for root in (self.work, self.data, self.home):
            root.mkdir(mode=0o700)
        self.api = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.api.requests = []
        self.api.waiting = threading.Event()
        self.api.disconnected = threading.Event()
        self.api.release = threading.Event()
        serve = threading.Thread(target=self.api.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        serve.start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        self.addCleanup(self.api.release.set)
        provider = {
            "api": "openai-completions",
            "options": {"baseURL": f"http://127.0.0.1:{self.api.server_port}/v1", "apiKey": KEY},
            "models": {
                "alpha": {"modalities": {"input": ["text", "image"]}},
                "beta": {"thinking": {"effortOptions": ["low", "high"]}},
                "hidden": {"enabled": False},
            },
        }
        config = {"custom_provider": {"fixture": provider}, "defaultModel": PROVIDER + "alpha"}
        profile = self.data / "config.json"
        profile.write_text(json.dumps(config))
        profile.chmod(0o600)
        self.start()
        self.addCleanup(self.close)

    def start(self, permission="full", *extra):
        self.received = bytearray()
        self.serial = 0
        self.env = {
            "HOME": str(self.home),
            "MINIMAX_DATA_DIR": str(self.data),
            "MINIMAX_PROFILE": "wire-test",
            "PATH": os.environ["PATH"],
            "ALL_PROXY": "http://127.0.0.1:1",
            "NO_PROXY": "127.0.0.1",
        }
        self.proc = subprocess.Popen(
            [str(BIN), "acp", "--cwd", str(self.work), "--permission", permission, *extra],
            cwd=self.work, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=self.env, bufsize=0,
        )

    def close(self):
        if self.proc is None:
            return
        proc, self.proc = self.proc, None
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        self.assertEqual(proc.returncode, 0, stderr.decode(errors="replace"))
        self.assertNotIn(KEY.encode(), stdout + stderr)
        self.assertFalse(self.received or stdout, "unexpected trailing output")

    def send(self, raw):
        remaining = memoryview(raw)
        while remaining:
            remaining = remaining[self.proc.stdin.write(remaining):]

    def read(self, timeout=5):
        until = time.monotonic() + timeout
        while b"\n" not in self.received:
            ready = select.select([self.proc.stdout], [], [], max(0, until - time.monotonic()))[0]
            self.assertTrue(ready, "timeout reading an ACP frame")
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            self.assertTrue(chunk, "unexpected EOF")
            self.received.extend(chunk)
        line, _, self.received = self.received.partition(b"\n")
        self.assertNotIn(KEY.encode(), line)
        value = json.loads(line)
        self.assertEqual(value["jsonrpc"], "2.0")
        return value

    def response(self, rid, error=None):
        updates = []
        while True:
            frame = self.read()
            if "id" in frame:
                self.assertEqual(frame["id"], rid)
                if error is not None:
                    self.assertEqual(frame["error"]["code"], error, frame)
                    self.assertNotIn("result", frame)
                    return frame["error"], updates
                self.assertNotIn("error", frame, frame)
                return frame["result"], updates
            self.assertEqual(frame["method"], "session/update")
            updates.append(frame["params"]["update"])

    def request(self, method, params, error=None):
        self.serial += 1
        self.send(packet(method, params, self.serial))
        return self.response(self.serial, error)

    def initialize(self):
        answer, updates = self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        self.assertEqual(updates, [])
        self.assertEqual(answer["agentInfo"]["name"], "minimax-code")
        self.assertNotIn("authMethods", answer)
        self.assertEqual(answer["protocolVersion"], 1)
        self.assertEqual(answer["_meta"]["minimax-code/profile"], "wire-test")
        self.assertTrue(answer["_meta"]["sideQuestion"]["supported"])
        self.assertTrue(answer["agentCapabilities"]["loadSession"])
        self.assertTrue(answer["agentCapabilities"]["promptCapabilities"]["image"])
        self.assertFalse(answer["agentCapabilities"]["mcpCapabilities"]["http"])
        return answer

    def commands(self, sid):
        value = self.read()
        self.assertEqual(value["method"], "session/update")
        self.assertEqual(value["params"]["sessionId"], sid)
        update = value["params"]["update"]
        self.assertEqual(update["sessionUpdate"], "available_commands_update")
        self.assertIn("help", {entry["name"] for entry in update["availableCommands"]})

    def new(self, cwd=None):
        result, _ = self.request("session/new", {"cwd": str(cwd or self.work), "mcpServers": []})
        sid = result["sessionId"]
        self.assertTrue(sid)
        self.commands(sid)
        return sid, result

    def start_asking(self, *extra):
        self.close()
        self.start("ask", *extra)
        self.initialize()
        sid, result = self.new()
        self.assertIn("Ask", result["modes"]["availableModes"][0]["description"])
        return sid

    def permission(self, sid, name="write", filename="allowed.txt"):
        while True:
            frame = self.read()
            if "id" in frame:
                break
            self.assertEqual(frame["method"], "session/update")
            self.assertEqual(frame["params"]["sessionId"], sid)
        self.assertEqual(frame.get("method"), "session/request_permission", frame)
        self.assertIsInstance(frame["id"], str)
        params = frame["params"]
        self.assertEqual(params["sessionId"], sid)
        self.assertEqual([(o["optionId"], o["kind"]) for o in params["options"]],
                         [("allow-once", "allow_once"), ("deny", "reject_once")])
        tool = params["toolCall"]
        self.assertEqual(tool["kind"], "edit")
        self.assertEqual(tool["status"], "pending")
        self.assertEqual(tool["name"], name)
        self.assertEqual(tool["locations"], [{"path": str(self.work / filename)}])
        return frame["id"], tool

    def test_approval_is_once_and_bound_to_one_tool_call(self):
        sid = self.start_asking()
        self.send(packet("session/prompt", prompt(sid, text("twice")), "one"))
        rid, initial = self.permission(sid)
        self.assertEqual(initial["toolCallId"], "twice-1")
        self.assertEqual(initial["rawInput"], {"path": "allowed.txt", "content": "old\n"})
        offered = {item["function"]["name"] for item in self.api.requests[-1]["tools"]}
        self.assertTrue({"read", "write", "edit"}.issubset(offered))
        self.assertFalse({"bash", "shell", "task", "task_append", "advisor"}.intersection(offered))
        self.assertFalse((self.work / "allowed.txt").exists())
        self.send(decision(rid, "allow-once"))
        second, tool = self.permission(sid, filename="second.txt")
        self.assertNotEqual(second, rid)
        self.assertEqual(tool["toolCallId"], "twice-2")
        self.assertEqual((self.work / "allowed.txt").read_text(), "old\n")
        self.send(decision(rid, "allow-once") + decision(second, "deny") + decision(second, "allow-once"))
        result, events = self.response("one")
        self.assertEqual(result["stopReason"], "end_turn")
        self.assertEqual([u["status"] for u in events if u.get("toolCallId") == "twice-2"], ["failed"])
        self.assertFalse((self.work / "second.txt").exists())
        self.send(packet("session/prompt", prompt(sid, text("edit")), "two"))
        edit_id, edit = self.permission(sid, name="edit")
        self.assertNotIn(edit_id, [rid, second])
        self.assertEqual(edit["rawInput"], {"file_path": "allowed.txt", "old_string": "old", "new_string": "new"})
        self.assertEqual((self.work / "allowed.txt").read_text(), "old\n")
        self.send(decision(edit_id, "allow-once"))
        self.assertEqual(self.response("two")[0]["stopReason"], "end_turn")
        self.assertEqual((self.work / "allowed.txt").read_text(), "new\n")

    def read_target(self, sid):
        result, events = self.request("session/prompt", prompt(sid, text("read-target")))
        self.assertEqual(result["stopReason"], "end_turn")
        states = [u["status"] for u in events if u.get("toolCallId") == "read-target-1"]
        self.assertEqual(states[-1], "completed")

    def decide_overwrite(self, sid, expected, *, choice="allow-once", operation="write", stale=None):
        self.serial += 1
        self.send(packet("session/prompt", prompt(sid, text(operation)), self.serial))
        rid, tool = self.permission(sid)
        self.assertEqual(tool["toolCallId"], operation + "-1")
        self.assertEqual(tool["rawInput"]["path"], "allowed.txt")
        if stale is not None:
            self.assertNotEqual(rid, stale)
            self.send(decision(stale, "allow-once"))
        self.send(decision(rid, choice))
        result, events = self.response(self.serial)
        self.assertEqual(result["stopReason"], "end_turn")
        states = [u["status"] for u in events if u.get("toolCallId") == tool["toolCallId"]]
        answer = self.api.requests[-1]["messages"][-1]
        self.assertEqual(answer["role"], "tool")
        self.assertEqual(states, [expected], answer)
        return rid, answer["content"]

    def test_prior_read_allows_an_unchanged_overwrite_with_fresh_consent(self):
        sid = self.start_asking()
        target = self.work / "allowed.txt"
        target.write_text("initial\n")
        self.read_target(sid)
        first, _ = self.decide_overwrite(sid, "completed")
        self.assertEqual(target.read_text(), "old\n")
        denied, _ = self.decide_overwrite(sid, "failed", choice="deny", operation="overwrite", stale=first)
        self.assertEqual(target.read_text(), "old\n")
        accepted, _ = self.decide_overwrite(sid, "completed", operation="overwrite")
        self.assertNotIn(accepted, (denied, first))
        self.assertEqual(target.read_text(), "next\n")

    def test_prior_read_detects_changed_content_until_it_is_read_again(self):
        sid = self.start_asking()
        target = self.work / "allowed.txt"
        target.write_text("before\n")
        self.read_target(sid)
        target.write_text("edited\n")
        refused, detail = self.decide_overwrite(sid, "failed")
        self.assertIn("changed since it was read", detail)
        self.assertEqual(target.read_text(), "edited\n")
        self.read_target(sid)
        accepted, _ = self.decide_overwrite(sid, "completed")
        self.assertNotEqual(accepted, refused)
        self.assertEqual(target.read_text(), "old\n")

    def test_prior_read_is_not_shared_or_restored_from_history(self):
        sid = self.start_asking()
        target = self.work / "allowed.txt"
        target.write_text("initial\n")
        self.read_target(sid)
        args = {"cwd": str(self.work), "sessionId": sid, "mcpServers": []}
        saved = json.loads(next(self.data.rglob(sid + ".json")).read_text())
        self.assertFalse({"ledger", "readLedger", "workspaceIdentity", "observedFiles"}.intersection(saved))
        other, _ = self.new()
        branch, _ = self.request("session/fork", args)
        self.commands(branch["sessionId"])
        for candidate in (other, branch["sessionId"]):
            _, detail = self.decide_overwrite(candidate, "failed")
            self.assertIn("before overwriting", detail)
            self.assertEqual(target.read_text(), "initial\n")
        self.decide_overwrite(sid, "completed")
        self.request("session/close", {"sessionId": sid})
        self.request("session/resume", args)
        self.commands(sid)
        _, detail = self.decide_overwrite(sid, "failed", operation="overwrite")
        self.assertIn("before overwriting", detail)
        self.assertEqual(target.read_text(), "old\n")

    def test_prior_read_is_discarded_on_checkpoint_conflict(self):
        sid = self.start_asking()
        target = self.work / "allowed.txt"
        target.write_text("initial\n")
        self.request("session/prompt", prompt(sid, text("primary")))
        path = next(self.data.rglob(sid + ".json"))
        snapshot = path.read_bytes()
        record = json.loads(snapshot)
        record["revision"] += 1
        path.write_text(json.dumps(record))
        error, events = self.request("session/prompt", prompt(sid, text("read-target")), -32603)
        self.assertIn("changed in another process", error["message"])
        self.assertEqual([u["status"] for u in events if u.get("toolCallId") == "read-target-1"][-1], "completed")
        path.write_bytes(snapshot)
        _, detail = self.decide_overwrite(sid, "failed")
        self.assertIn("before overwriting", detail)
        self.assertEqual(target.read_text(), "initial\n")

    def test_side_and_cancelled_reads_do_not_authorize_later_overwrites(self):
        sid = self.start_asking()
        target = self.work / "allowed.txt"
        target.write_text("initial\n")
        self.request("session/prompt", prompt(sid, text("primary")))
        self.request("mcode/session/btw", {"sessionId": sid, "question": "read-target"})
        self.assertIn("initial", self.api.requests[-1]["messages"][-1]["content"])
        _, detail = self.decide_overwrite(sid, "failed")
        self.assertIn("before overwriting", detail)
        self.send(packet("session/prompt", prompt(sid, text("read-pause")), "cancel-read"))
        self.assertTrue(self.api.waiting.wait(4))
        self.assertIn("initial", self.api.requests[-1]["messages"][-1]["content"])
        self.send(packet("session/cancel", {"sessionId": sid}))
        self.assertEqual(self.response("cancel-read")[0]["stopReason"], "cancelled")
        self.assertTrue(self.api.disconnected.wait(2))
        _, detail = self.decide_overwrite(sid, "failed")
        self.assertIn("before overwriting", detail)
        self.assertEqual(target.read_text(), "initial\n")

    def test_rejects_unrecognized_decisions_and_disallowed_operations(self):
        sid = self.start_asking()
        for respond in (
            lambda rid: decision(rid, "allow-always"),
            lambda rid: reply(rid, result={"outcome": {"outcome": "cancelled"}}),
            lambda rid: reply(rid, error={"code": -32601, "message": "unsupported"}),
            lambda rid: reply(rid, result={"outcome": {"outcome": "selected", "optionId": "allow-once"}},
                              error={"code": 1}),
        ):
            self.send(packet("session/prompt", prompt(sid, text("write")), "request"))
            rid, _ = self.permission(sid)
            self.send(decision("wrong-id", "allow-once") + respond(rid))
            _, events = self.response("request")
            self.assertTrue(any(event.get("status") == "failed" for event in events))
            self.assertFalse((self.work / "allowed.txt").exists())
        for op in ("shell", "outside"):
            result, events = self.request("session/prompt", prompt(sid, text(op)))
            self.assertEqual(result["stopReason"], "end_turn")
            self.assertTrue(any(event.get("status") == "failed" for event in events))
        self.assertFalse((self.work / "forbidden.txt").exists())
        self.assertFalse((self.work.parent / "forbidden.txt").exists())
        self.request("session/set_mode", {"sessionId": sid, "modeId": "plan"})
        self.request("session/prompt", prompt(sid, text("write")))
        self.assertFalse((self.work / "allowed.txt").exists())

    def test_cancellation_and_eof_deny_an_outstanding_approval(self):
        sid = self.start_asking()
        self.send(packet("session/prompt", prompt(sid, text("write")), "request"))
        rid, _ = self.permission(sid)
        self.send(packet("session/cancel", {"sessionId": sid}) + decision(rid, "allow-once"))
        self.assertEqual(self.response("request")[0]["stopReason"], "cancelled")
        self.assertFalse((self.work / "allowed.txt").exists())
        self.assertEqual(self.request("session/list", {})[0]["sessions"], [])
        self.send(packet("session/prompt", prompt(sid, text("write")), "next"))
        self.permission(sid)
        self.proc.stdin.close()
        self.response("next")
        self.close()
        self.assertFalse((self.work / "allowed.txt").exists())

    def test_approval_respects_turn_timeout(self):
        sid = self.start_asking("--timeout", "500ms")
        self.send(packet("session/prompt", prompt(sid, text("write")), "request"))
        self.permission(sid)
        error, _ = self.response("request", -32603)
        self.assertIn("timed out", error["message"])
        self.assertFalse((self.work / "allowed.txt").exists())
        self.assertEqual(self.request("session/list", {})[0]["sessions"], [])

    def test_cancel_releases_approval_wait_without_a_client_reply(self):
        sid = self.start_asking()
        self.send(packet("session/prompt", prompt(sid, text("write")), "waiting"))
        self.permission(sid)
        started = time.monotonic()
        self.send(packet("session/cancel", {"sessionId": sid}))
        self.assertEqual(self.response("waiting")[0]["stopReason"], "cancelled")
        self.assertLess(time.monotonic() - started, 3)
        self.assertFalse((self.work / "allowed.txt").exists())
        self.assertEqual(self.request("session/list", {})[0]["sessions"], [])

    def test_overlong_line_discards_through_delimiter_and_resumes(self):
        self.send(b"x" * (4 * 1024 * 1024 + 1) + b"\n" + packet("initialize", {"protocolVersion": 1}, 77))
        error, _ = self.response(None, -32700)
        self.assertIn("4 MiB", error["message"])
        self.assertEqual(self.response(77)[0]["protocolVersion"], 1)

    def test_workspace_is_rechecked_after_attachment(self):
        self.initialize()
        folder = self.work / "child"
        folder.mkdir()
        sid, _ = self.new(folder)
        folder.rmdir()
        folder.symlink_to(self.home, target_is_directory=True)
        self.request("session/prompt", prompt(sid, text("hello")), -32602)
        self.assertFalse(self.api.requests)

    def test_full_queue_preserves_cancellation_and_reports_retryable_overflow(self):
        self.initialize()
        sid, _ = self.new()
        self.send(packet("session/prompt", prompt(sid, text("wait")), "active"))
        self.assertTrue(self.api.waiting.wait(4))
        queued = [packet("session/prompt", prompt(sid, text("queued")), rid) for rid in range(33)]
        self.send(b"".join(queued) + packet("session/cancel", {"sessionId": sid}))
        error, _ = self.response(32, -32603)
        self.assertTrue(error["data"]["retryable"])
        self.assertEqual(error["data"]["code"], "local_session_busy")
        self.assertEqual(self.response("active")[0]["stopReason"], "cancelled")
        for rid in range(32):
            self.assertEqual(self.response(rid)[0]["stopReason"], "cancelled")
        self.assertTrue(self.api.disconnected.wait(2))
        self.assertEqual(len(self.api.requests), 1)
        self.assertEqual(self.request("session/list", {})[0]["sessions"], [])

    def test_full_queue_does_not_block_a_permission_reply(self):
        sid = self.start_asking()
        self.send(packet("session/prompt", prompt(sid, text("write")), "active"))
        approval, _ = self.permission(sid)
        queued = [packet("session/list", {}, rid) for rid in range(33)]
        self.send(b"".join(queued) + decision(approval, "allow-once"))
        self.response(32, -32603)
        self.assertEqual(self.response("active")[0]["stopReason"], "end_turn")
        self.assertEqual((self.work / "allowed.txt").read_text(), "old\n")
        for rid in range(32):
            self.assertEqual(self.response(rid)[0]["sessions"][0]["sessionId"], sid)

    def test_first_edit_rejects_replaced_parent_during_approval(self):
        sid = self.start_asking()
        nested = self.work / "nested"
        nested.mkdir()
        target = nested / "allowed.txt"
        target.write_text("old\n")
        # No earlier read or write. The pending approval must identify the
        # directory in which this edit was initially proposed.
        self.send(packet("session/prompt", prompt(sid, text("nested-edit")), "pending-edit"))
        rid, call = self.permission(sid, name="edit", filename="nested/allowed.txt")
        self.assertEqual(call["rawInput"]["old_string"], "old")
        moved = self.work / "original"
        nested.rename(moved)
        nested.mkdir()
        target.write_text("old\n")
        self.send(decision(rid, "allow-once"))
        result, events = self.response("pending-edit")
        self.assertEqual(result["stopReason"], "end_turn")
        self.assertEqual(target.read_text(), "old\n")
        self.assertEqual((moved / "allowed.txt").read_text(), "old\n")
        states = [u["status"] for u in events if u.get("toolCallId") == call["toolCallId"]]
        self.assertEqual(states, ["failed"])

    def test_workspace_swap_while_approval_is_pending_refuses_the_write(self):
        sid = self.start_asking()
        self.send(packet("session/prompt", prompt(sid, text("write")), "swap"))
        rid, _ = self.permission(sid)
        original = self.work.with_name("original")
        self.work.rename(original)
        self.work.mkdir(mode=0o700)
        self.send(decision(rid, "allow-once"))
        error, _ = self.response("swap", -32602)
        self.assertIn("workspace changed", error["message"])
        self.assertFalse((original / "allowed.txt").exists())
        self.assertFalse((self.work / "allowed.txt").exists())
        self.assertFalse(list(self.data.rglob(sid + ".json")))

    def test_workspace_swap_during_model_request_never_requests_approval(self):
        self.close()
        self.start("ask")
        self.initialize()
        folder = self.work / "attached"
        folder.mkdir()
        sid, _ = self.new(folder)
        self.send(packet("session/prompt", prompt(sid, text("delayed-write")), "swap"))
        self.assertTrue(self.api.waiting.wait(4))
        original = self.work / "original"
        folder.rename(original)
        folder.mkdir()
        self.api.release.set()
        self.response("swap", -32602)
        self.assertFalse((original / "allowed.txt").exists())
        self.assertFalse((folder / "allowed.txt").exists())
        self.assertFalse(list(self.data.rglob(sid + ".json")))

    def test_pinned_file_tools_refuse_replacement_while_waiting_for_model(self):
        self.initialize()
        folder = self.work / "project"
        folder.mkdir()
        (folder / "hello.txt").write_text("expected contents")
        sid, _ = self.new(folder)
        self.send(packet("session/prompt", prompt(sid, text("delayed-read")), "read"))
        self.assertTrue(self.api.waiting.wait(4))
        folder.rename(self.work / "old-project")
        folder.mkdir()
        (folder / "hello.txt").write_text("replacement contents")
        self.api.release.set()
        _, updates = self.response("read", -32602)
        self.assertNotIn("replacement contents", json.dumps(updates))
        self.assertNotIn("replacement contents", json.dumps(self.api.requests))
        self.assertTrue(any(event.get("toolCallId") == "read-1" and event.get("status") == "failed"
                            for event in updates))

    def test_read_only_sandbox_overrides_ask_in_modes_status_and_tools(self):
        self.close()
        self.start("ask", "--sandbox", "read-only")
        self.initialize()
        sid, state = self.new()
        self.assertIn("read-only", state["modes"]["availableModes"][0]["description"])
        _, events = self.request("session/prompt", prompt(sid, text("/status")))
        self.assertIn("Read only", events[-1]["content"]["text"])
        self.request("session/prompt", prompt(sid, text("write")))
        offered = {item["function"]["name"] for item in self.api.requests[-1]["tools"]}
        self.assertFalse({"bash", "shell", "write", "edit"}.intersection(offered))
        self.assertFalse((self.work / "allowed.txt").exists())

    def test_side_questions_have_no_parent_or_filesystem_side_effects(self):
        sid = self.start_asking()
        self.request("mcode/session/btw", {"sessionId": sid, "question": "early"}, -32602)
        self.request("session/prompt", prompt(sid, text("/btw")), -32602)
        self.request("session/prompt", prompt(sid, text("primary")))
        path = next(self.data.rglob(sid + ".json"))
        before = path.read_bytes()
        for method, key in (("mcode/session/btw", "question"), ("_session/side_question", "text")):
            answer, updates = self.request(method, {"sessionId": sid, key: "write"})
            self.assertEqual(answer, {"answer": "local answer"})
            self.assertFalse(updates)
            self.assertFalse((self.work / "allowed.txt").exists())
            offered = {item["function"]["name"] for item in self.api.requests[-1]["tools"]}
            self.assertFalse({"bash", "task", "task_append", "write", "edit"}.intersection(offered))
        for command in ("/btw second", "/side third"):
            result, events = self.request("session/prompt", prompt(sid, text(command)))
            self.assertEqual(result["stopReason"], "end_turn")
            self.assertEqual([u["content"] for u in events], [text("local answer")])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(self.request("session/list", {})[0]["sessions"]), 1)
        self.request("session/prompt", prompt(sid, text("after")))
        users = [m["content"] for m in self.api.requests[-1]["messages"] if m["role"] == "user"]
        self.assertEqual(users, ["primary", "after"])

    def test_side_question_cancellation_reaps_the_request(self):
        self.initialize()
        sid, _ = self.new()
        self.request("session/prompt", prompt(sid, text("primary")))
        self.send(packet("mcode/session/btw", {"sessionId": sid, "question": "wait"}, "side"))
        self.assertTrue(self.api.waiting.wait(4))
        self.send(packet("session/cancel", {"sessionId": sid}))
        self.response("side", -32800)
        self.assertTrue(self.api.disconnected.wait(2))
        self.assertEqual(len(self.request("session/list", {})[0]["sessions"]), 1)

    def test_activation_notifications_require_client_opt_in(self):
        self.initialize()
        sid, _ = self.new()
        args = {"sessionId": sid}
        self.assertEqual(self.request("session/activate", args), (args, []))
        self.request("session/close", args)
        self.close()
        self.start()
        capabilities = {"_meta": {"minimax-code/extensions": {"version": 1, "notifications": True}}}
        answer, _ = self.request("initialize", {"protocolVersion": 1, "clientCapabilities": capabilities})
        methods = answer["_meta"]["minimax-code/extensions"]["methods"]
        self.assertTrue({"session/activate", "mcode/session/activate", "mcode/session/btw"}.issubset(methods))
        sid, _ = self.new()
        for method in ("mcode/session/activate", "session/close"):
            self.send(packet(method, {"sessionId": sid}, method))
            update = self.read()
            self.assertEqual(update["method"], "mcode/session/current_session_update")
            self.assertEqual(update["params"], {"sessionId": None if method == "session/close" else sid})
            self.response(method)
        self.request("session/activate", {"sessionId": sid}, -32002)

    def test_offline_session_management_defers_authentication_until_prompt(self):
        (self.data / "config.json").unlink()
        self.initialize()
        self.assertEqual(self.request("session/list", {})[0]["sessions"], [])
        sid, _ = self.new()
        self.request("session/prompt", prompt(sid, text("/help")))
        self.request("session/prompt", prompt(sid, text("model request")), -32000)
        self.request("session/close", {"sessionId": sid})
        _, events = self.request("session/load", {"cwd": str(self.work), "sessionId": sid})
        self.commands(sid)
        self.assertEqual(events, [])
        self.assertFalse(self.api.requests)

    def test_partial_frames_errors_notifications_and_eof(self):
        raw = packet("initialize", {"protocolVersion": 1}, "𝄞")
        cut = raw.index("𝄞".encode()) + 2
        self.send(raw[:cut])
        self.assertFalse(select.select([self.proc.stdout], [], [], 0.05)[0])
        self.send(raw[cut:-1] + b"\r\n\n" + b"{\n\xff\nnull\n[]\n")
        self.response("𝄞")
        for code in (-32700, -32700, -32600, -32600):
            self.response(None, code)
        self.send(packet("unknown", {}) + packet("session/cancel", {"sessionId": "none"}))
        self.request("unsupported", {}, -32601)
        self.request("session/list", [], -32602)
        self.send(packet("session/list", {}, 0).rstrip(b"\n"))
        self.proc.stdin.close()
        self.assertEqual(self.response(0)[0], {"sessions": []})

    def test_workspace_boundary_and_invalid_requests(self):
        self.initialize()
        (self.work / "escape").symlink_to(self.home, target_is_directory=True)
        (self.work / "file").write_text("ordinary file")
        for cwd in (".", str(self.home), str(self.work / "escape"), str(self.work / "missing"),
                    str(self.work / "file"), str(self.work) + "\0"):
            self.request("session/new", {"cwd": cwd}, -32602)
        for key, value in (("additionalDirectories", [str(self.home)]),
                           ("mcpServers", [{"command": "ignored", "args": [], "env": []}]),
                           ("mcpServers", "not an array")):
            self.request("session/new", {"cwd": str(self.work), key: value}, -32602)
        self.request("session/list", {"cursor": "nonsense"}, -32602)
        self.request("session/load", {"cwd": str(self.work), "sessionId": "missing"}, -32002)
        self.request("session/prompt", prompt("missing", text("hello")), -32002)
        sid, _ = self.new()
        self.request("session/set_mode", {"sessionId": sid, "modeId": "full"}, -32602)
        self.request("session/set_model", {"sessionId": sid, "modelId": PROVIDER + "hidden"}, -32602)
        self.request("session/set_config_option",
                     {"sessionId": sid, "configId": "permissionMode", "value": "bypassPermissions"}, -32602)
        for bad in ([], [text(False)], [{"type": "audio"}], [{"type": "image", "mimeType": "image/png", "data": "!"}]):
            self.request("session/prompt", {"sessionId": sid, "prompt": bad}, -32602)
        self.request("session/close", {"sessionId": sid})
        self.assertEqual(self.request("session/list", {})[0]["sessions"], [])
        self.request("session/close", {"sessionId": sid}, -32002)
        self.assertEqual(self.api.requests, [])

    def test_logical_minimax_selection_follows_profile_billing_source(self):
        self.close()
        profile = self.data / "config.json"
        settings = {
            "custom_provider": json.loads(profile.read_text())["custom_provider"],
            "defaultModel": "minimax/MiniMax-M3",
            "minimaxModelSource": "minimax_api_key",
            "minimax_api": {"apiKey": KEY, "baseURL": f"http://127.0.0.1:{self.api.server_port}/anthropic"},
        }
        profile.write_text(json.dumps(settings))
        self.start()
        self.initialize()
        sid, state = self.new()
        model = state["models"]["currentModelId"]
        self.assertEqual(model, settings["defaultModel"])
        visible = next(entry for entry in state["models"]["availableModels"] if entry["modelId"] == model)
        self.assertEqual(visible["_meta"]["minimax-code/model"]["providerId"], "minimax")
        custom, _ = self.request("session/set_model", {"sessionId": sid, "modelId": PROVIDER + "alpha"})
        visible = {entry["modelId"] for entry in custom["models"]["availableModels"]}
        self.assertIn(model, visible)
        self.assertFalse(any(name.startswith("minimax_api/") for name in visible))
        self.request("session/set_model", {"sessionId": sid, "modelId": "minimax_api/MiniMax-M3"}, -32602)
        switched, _ = self.request("session/set_config_option",
                                   {"sessionId": sid, "configId": "model", "value": model})
        current = next(option for option in switched["configOptions"] if option["id"] == "model")
        self.assertEqual(current["currentValue"], model)
        self.request("session/set_model", {"sessionId": sid, "modelId": model})
        self.request("session/prompt", prompt(sid, text("/status")))
        stored = json.loads(next(self.data.rglob(sid + ".json")).read_text())
        self.assertEqual(stored["model"], model)
        self.close()

        # Keep the key and endpoint present. A mistakenly saved physical id
        # would bypass the user's switch and send a request to the old route.
        settings["minimaxModelSource"] = "token_plan"
        profile.write_text(json.dumps(settings))
        self.start()
        self.initialize()
        args = {"cwd": str(self.work), "sessionId": sid, "mcpServers": []}
        self.request("session/resume", args)
        self.commands(sid)
        self.request("session/prompt", prompt(sid, text("follow profile")), -32000)
        self.assertFalse(self.api.requests)

    def test_explicit_minimax_api_selection_only_exposes_the_pinned_current_id(self):
        profile = self.data / "config.json"
        settings = json.loads(profile.read_text())
        model = "minimax_api/MiniMax-M3"
        settings.update(defaultModel=model, minimaxModelSource="minimax_api_key",
                        minimax_api={"apiKey": KEY, "baseURL": f"http://127.0.0.1:{self.api.server_port}/anthropic"})
        profile.write_text(json.dumps(settings))
        self.initialize()
        sid, state = self.new()
        self.assertEqual(state["models"]["currentModelId"], model)
        choices = [entry["modelId"] for entry in state["models"]["availableModels"]]
        self.assertEqual([entry for entry in choices if entry.startswith("minimax_api/")], [model])
        self.assertIn("minimax/MiniMax-M3", choices)
        self.assertIn("minimax/MiniMax-M4", choices)
        self.request("session/set_model", {"sessionId": sid, "modelId": model})
        self.request("session/prompt", prompt(sid, text("/status")))
        stored = json.loads(next(self.data.rglob(sid + ".json")).read_text())
        self.assertEqual(stored["model"], model)
        self.assertFalse(self.api.requests)

    def set_thinking_profile(self, mode, selection):
        profile = self.data / "config.json"
        settings = json.loads(profile.read_text())
        target = settings["custom_provider"]["fixture"]["models"]["beta"]
        target["thinking_config"] = {"mode": mode, "default_value": "true"}
        settings["defaultModel"] = selection
        profile.write_text(json.dumps(settings))

    def assert_no_effort(self, state, sid, base):
        self.assertNotIn("thinkingEffort", [entry["id"] for entry in state["configOptions"]])
        model = next(entry for entry in state["models"]["availableModels"] if entry["modelId"] == base)
        metadata = model["_meta"]["minimax-code/model"]
        self.assertNotIn("effortOptions", metadata.get("thinking", {}))
        self.request("session/set_config_option",
                     {"sessionId": sid, "configId": "thinkingEffort", "value": "high"}, -32602)

    def test_forced_off_denies_effort_and_contradictory_variant(self):
        base = PROVIDER + "beta"
        self.set_thinking_profile("forced_off", base)
        self.initialize()
        sid, state = self.new()
        self.assert_no_effort(state, sid, base)
        self.request("session/set_model", {"sessionId": sid, "modelId": base + "#thinking"}, -32602)
        self.request("session/prompt", prompt(sid, text("no thinking")))
        self.assertEqual(self.api.requests[-1]["reasoning_effort"], "none")

    def test_switchable_model_echo_preserves_saved_off_until_explicitly_changed(self):
        base = PROVIDER + "beta"
        self.set_thinking_profile("switchable", base + "#none-thinking")
        self.initialize()
        sid, _ = self.new()
        self.request("session/prompt", prompt(sid, text("save off")))
        path = next(self.data.rglob(sid + ".json"))
        self.assertEqual(json.loads(path.read_text())["model"], base + "#none-thinking")
        self.request("session/close", {"sessionId": sid})
        state, _ = self.request("session/resume", {"cwd": str(self.work), "sessionId": sid})
        self.commands(sid)
        current = state["models"]["currentModelId"]
        echoed, _ = self.request("session/set_model", {"sessionId": sid, "modelId": current})
        self.assertEqual(json.loads(path.read_text())["model"], base + "#none-thinking")
        self.assert_no_effort(echoed, sid, base)
        self.request("session/prompt", prompt(sid, text("keep off")))
        self.assertEqual(self.api.requests[-1]["reasoning_effort"], "none")

        enabled, _ = self.request("session/set_model", {"sessionId": sid, "modelId": base + "#thinking"})
        self.assertEqual(json.loads(path.read_text())["model"], base + "#thinking")
        self.assertIn("thinkingEffort", [item["id"] for item in enabled["configOptions"]])
        self.request("session/set_config_option", {"sessionId": sid, "configId": "thinkingEffort", "value": "high"})
        self.request("session/prompt", prompt(sid, text("use high")))
        self.assertEqual(self.api.requests[-1]["reasoning_effort"], "high")

        self.request("session/set_config_option", {"sessionId": sid, "configId": "model", "value": base + "#none-thinking"})
        self.assertNotIn("effort", json.loads(path.read_text()))
        self.request("session/set_model", {"sessionId": sid, "modelId": base + "#unknown"}, -32602)
        self.request("session/prompt", prompt(sid, text("back off")))
        self.assertEqual(self.api.requests[-1]["reasoning_effort"], "none")

    def test_first_echo_respects_thinking_off_in_profile(self):
        base = PROVIDER + "beta"
        self.set_thinking_profile("switchable", base + "#none-thinking")
        self.initialize()
        sid, _ = self.new()
        self.request("session/set_config_option", {"sessionId": sid, "configId": "model", "value": base})
        self.request("session/prompt", prompt(sid, text("profile off")))
        self.assertEqual(self.api.requests[-1]["reasoning_effort"], "none")

    def checkpoint_effort(self, model):
        sid, _ = self.new()
        self.request("session/prompt", prompt(sid, text("initial turn")))
        self.request("session/set_model", {"sessionId": sid, "modelId": model})
        self.request("session/set_config_option",
                     {"sessionId": sid, "configId": "thinkingEffort", "value": "low"})
        self.request("session/close", {"sessionId": sid})
        record = json.loads(next(self.data.rglob(sid + ".json")).read_text())
        self.assertEqual(record["effort"], "low")
        return sid, record["model"]

    def resume_outside_acp(self, sid, surface, expected=0):
        args = ["--session", sid]
        stdin = "continue\n/exit\n"
        if surface == "exec":
            args = ["exec", "--output-format=json", *args, "continue"]
            stdin = ""
        run = subprocess.run([BIN, *args], cwd=self.work, env=self.env, text=True, capture_output=True,
                             input=stdin, timeout=10)
        self.assertEqual(run.returncode, expected, run.stderr)
        self.assertNotIn(KEY, run.stdout + run.stderr)

    def test_effort_checkpoint_resumes_without_an_intervening_acp_inference(self):
        self.initialize()
        base = PROVIDER + "beta"
        for surface in ("exec", "terminal"):
            for force_off in (False, True):
                with self.subTest(surface=surface, force_off=force_off):
                    self.set_thinking_profile("switchable", PROVIDER + "alpha")
                    sid, model = self.checkpoint_effort(base)
                    if force_off:
                        self.set_thinking_profile("forced_off", PROVIDER + "alpha")
                    count = len(self.api.requests)
                    self.resume_outside_acp(sid, surface)
                    self.assertEqual(len(self.api.requests), count + 1)
                    sent = self.api.requests[-1]
                    self.assertEqual(sent["model"], "beta")
                    self.assertEqual(sent.get("reasoning_effort"), "none" if force_off else "low", model)
                    self.assertEqual(model, base + "#thinking")

    def test_effort_checkpoint_keeps_logical_minimax_billing_source(self):
        profile = self.data / "config.json"
        settings = json.loads(profile.read_text())
        settings.update(minimaxModelSource="minimax_api_key",
                        minimax_api={"apiKey": KEY, "baseURL": f"http://127.0.0.1:{self.api.server_port}/anthropic"})
        profile.write_text(json.dumps(settings))
        self.initialize()
        sid, model = self.checkpoint_effort("minimax/MiniMax-M4")
        self.assertEqual(model, "minimax/MiniMax-M4#thinking")
        settings["minimaxModelSource"] = "token_plan"
        profile.write_text(json.dumps(settings))
        count = len(self.api.requests)
        self.resume_outside_acp(sid, "exec", expected=3)
        self.assertEqual(len(self.api.requests), count)

    def test_effort_is_revalidated_on_load_and_cleared_on_auto_or_model_switch(self):
        self.initialize()
        sid, _ = self.new()
        self.request("session/set_model", {"sessionId": sid, "modelId": PROVIDER + "beta"})
        self.request("session/prompt", prompt(sid, text("/help")))
        path = next(self.data.rglob(sid + ".json"))

        def select_effort(value):
            self.request("session/set_config_option",
                         {"sessionId": sid, "configId": "thinkingEffort", "value": value})

        select_effort("low")
        self.assertEqual(json.loads(path.read_text())["effort"], "low")
        self.request("session/close", {"sessionId": sid})
        profile = self.data / "config.json"
        settings = json.loads(profile.read_text())
        settings["custom_provider"]["fixture"]["models"]["beta"]["thinking"]["effortOptions"] = ["high"]
        profile.write_text(json.dumps(settings))
        restored, _ = self.request("session/load", {"cwd": str(self.work), "sessionId": sid})
        self.commands(sid)
        effort = next(item for item in restored["configOptions"] if item["id"] == "thinkingEffort")
        self.assertEqual(effort["currentValue"], "auto")
        self.request("session/prompt", prompt(sid, text("use defaults")))
        self.assertNotEqual(self.api.requests[-1].get("reasoning_effort"), "low")
        select_effort("high")
        self.assertEqual(json.loads(path.read_text())["effort"], "high")
        select_effort("auto")
        self.assertNotIn("effort", json.loads(path.read_text()))
        select_effort("high")
        self.request("session/set_model", {"sessionId": sid, "modelId": PROVIDER + "alpha"})
        self.assertNotIn("effort", json.loads(path.read_text()))

    def test_thinking_aliases_persist_and_only_supported_levels_are_offered(self):
        profile = self.data / "config.json"
        settings = json.loads(profile.read_text())
        provider = settings["custom_provider"]["fixture"]
        provider["models"]["beta"]["thinking"]["effortOptions"] = [
            "disabled", "none-thinking", "thinking", "unknown", "thinking"
        ]
        settings["defaultModel"] = PROVIDER + "beta"
        profile.write_text(json.dumps(settings))
        self.initialize()
        sid, state = self.new()
        effort = next(item for item in state["configOptions"] if item["id"] == "thinkingEffort")
        self.assertEqual([opt["value"] for opt in effort["options"]], ["auto", "disabled", "none-thinking", "thinking"])
        args = {"cwd": str(self.work), "sessionId": sid}
        for level, wire in (("disabled", "none"), ("none-thinking", "none"), ("thinking", "medium")):
            self.request("session/set_config_option",
                         {"sessionId": sid, "configId": "thinkingEffort", "value": level})
            self.request("session/prompt", prompt(sid, text("use " + level)))
            self.assertEqual(self.api.requests[-1]["reasoning_effort"], wire)
            self.request("session/close", {"sessionId": sid})
            resumed, _ = self.request("session/resume", args)
            self.commands(sid)
            restored = next(item for item in resumed["configOptions"] if item["id"] == "thinkingEffort")
            self.assertEqual(restored["currentValue"], level)

    def test_model_mode_prompt_and_history(self):
        self.initialize()
        sid, result = self.new()
        self.assertEqual(result["models"]["currentModelId"], PROVIDER + "alpha")
        self.assertEqual(self.request("session/list", {})[0]["sessions"], [])
        choice, updates = self.request("session/set_model", {"sessionId": sid, "modelId": PROVIDER + "beta"})
        self.assertEqual(choice["models"]["currentModelId"], PROVIDER + "beta")
        self.assertEqual([u["sessionUpdate"] for u in updates], ["config_option_update"])
        self.request("session/set_config_option", {"sessionId": sid, "configId": "thinkingEffort", "value": "low"})
        self.request("session/set_mode", {"sessionId": sid, "modeId": "plan"})
        link = {"type": "resource_link", "name": "notes", "uri": "file:///notes"}
        answer, updates = self.request("session/prompt", prompt(sid, text("你好"), link))
        self.assertEqual(answer["stopReason"], "end_turn")
        self.assertEqual(answer["usage"]["totalTokens"], 14)
        self.assertEqual([u["sessionUpdate"] for u in updates], ["agent_message_chunk", "current_mode_update"])
        self.assertEqual(updates[0]["content"], text("local answer"))
        self.assertEqual(updates[-1]["currentModeId"], "plan")
        sent = self.api.requests[-1]
        self.assertEqual(sent["model"], "beta")
        self.assertEqual(sent["reasoning_effort"], "low")
        self.assertIn("Plan mode", sent["messages"][0]["content"])
        self.assertEqual(sent["messages"][-1]["content"], "你好\n\nReferenced resource: notes (file:///notes)")
        self.assertEqual(self.request("session/list", {})[0]["sessions"][0]["sessionId"], sid)
        saved = json.loads(next(self.data.rglob(sid + ".json")).read_text())
        self.assertEqual(saved["effort"], "low")
        self.assertIs(saved["plan"], True)
        self.assertEqual(saved["planText"], "local answer")
        self.close()
        self.start()
        self.initialize()
        args = {"cwd": str(self.work), "sessionId": sid, "mcpServers": []}
        loaded, history = self.request("session/load", args)
        self.commands(sid)
        self.assertEqual(loaded["modes"]["currentModeId"], "plan")
        self.assertEqual(loaded["models"]["currentModelId"], PROVIDER + "beta")
        effort = next(item for item in loaded["configOptions"] if item["id"] == "thinkingEffort")
        self.assertEqual(effort["currentValue"], "low")
        self.assertEqual([u["sessionUpdate"] for u in history], ["user_message_chunk", "agent_message_chunk"])
        self.assertEqual(history[0]["content"], text(sent["messages"][-1]["content"]))
        self.request("session/close", {"sessionId": sid})
        _, events = self.request("session/resume", args)
        self.commands(sid)
        self.assertFalse(events)
        self.request("session/prompt", prompt(sid, text("keep settings")))
        self.assertEqual(self.api.requests[-1]["reasoning_effort"], "low")
        child, _ = self.request("session/fork", args)
        self.assertNotEqual(child["sessionId"], sid)
        child_effort = next(item for item in child["configOptions"] if item["id"] == "thinkingEffort")
        self.assertEqual(child_effort["currentValue"], "low")
        self.commands(child["sessionId"])
        self.request("session/prompt", prompt(child["sessionId"], text("continue")))
        self.assertEqual(self.api.requests[-1]["messages"][-2]["content"], "local answer")
        self.assertEqual(self.api.requests[-1]["reasoning_effort"], "low")
        self.assertEqual(len(self.request("session/list", {})[0]["sessions"]), 2)

    def test_stream_and_tool_updates_stay_read_only(self):
        self.initialize()
        folder = self.work / "child"
        folder.mkdir()
        (folder / "hello.txt").write_text("correct workspace")
        (self.work / "hello.txt").write_text("wrong workspace")
        sid, _ = self.new(folder)
        self.send(packet("session/prompt", prompt(sid, text("stream")), "stream"))
        first = self.read()["params"]
        self.assertEqual(first["sessionId"], sid)
        self.assertEqual(first["update"]["content"], text("first "))
        self.api.release.set()
        answer, updates = self.response("stream")
        self.assertEqual(answer["stopReason"], "end_turn")
        self.assertEqual([u["content"] for u in updates], [text("second")])
        answer, updates = self.request("session/prompt", prompt(sid, text("tools")))
        self.assertEqual(answer["stopReason"], "end_turn")
        self.assertEqual(answer["usage"]["totalTokens"], 28)
        offered = {item["function"]["name"] for item in self.api.requests[-1]["tools"]}
        self.assertIn("read", offered)
        self.assertFalse(offered.intersection({"write", "bash", "edit"}))
        for tool, end in (("read-1", "completed"), ("write-2", "failed")):
            states = [u for u in updates if u.get("toolCallId") == tool]
            self.assertEqual(states[0]["sessionUpdate"], "tool_call")
            self.assertEqual([s["status"] for s in states], ["pending", "in_progress", end])
        self.assertIn("correct workspace", self.api.requests[-1]["messages"][-2]["content"])
        self.assertFalse((folder / "blocked.txt").exists())
        self.assertFalse((self.work / "blocked.txt").exists())
        self.assertEqual(self.request("session/list", {})[0]["sessions"], [])
        self.assertEqual(self.request("session/list", {"cwd": str(folder)})[0]["sessions"][0]["sessionId"], sid)
        self.request("session/load", {"cwd": str(self.work), "sessionId": sid}, -32602)

    def test_images_and_offline_commands(self):
        self.initialize()
        sid, _ = self.new()
        for cmd in ("/help", "/status", "/usage", "/skills", "/context", "/model", "/doctor", "/mcp"):
            result, events = self.request("session/prompt", prompt(sid, text(cmd)))
            self.assertEqual(result["stopReason"], "end_turn")
            self.assertEqual(events[-1]["sessionUpdate"], "agent_message_chunk")
        self.assertFalse(self.api.requests)
        image = {"type": "image", "mimeType": "image/png", "data": IMAGE}
        self.request("session/prompt", prompt(sid, text("describe"), image))
        parts = self.api.requests[-1]["messages"][-1]["content"]
        self.assertEqual(parts[1]["image_url"]["url"], f"data:image/png;base64,{IMAGE}")
        _, history = self.request("session/load", {"cwd": str(self.work), "sessionId": sid})
        self.commands(sid)
        self.assertEqual(history[1]["content"], image)
        self.request("session/prompt", prompt(sid, text("reject")), -32000)

    def test_cancel_reaps_provider_and_discards_transcript(self):
        self.initialize()
        sid, _ = self.new()
        self.send(packet("session/prompt", prompt(sid, text("wait")), "running"))
        self.assertTrue(self.api.waiting.wait(4))
        start = time.monotonic()
        self.send(packet("session/prompt", prompt(sid, text("queued")), "queued") +
                  packet("session/cancel", {"sessionId": sid}))
        for rid in ("running", "queued"):
            result, events = self.response(rid)
            self.assertEqual(result["stopReason"], "cancelled")
            self.assertFalse(events)
        self.assertLess(time.monotonic() - start, 3)
        self.assertTrue(self.api.disconnected.wait(2))
        threads = Path(f"/proc/{self.proc.pid}/task")
        if threads.exists():
            for child_list in threads.glob("*/children"):
                try:
                    children = child_list.read_text()
                except FileNotFoundError:
                    # A worker may already have exited since the directory scan.
                    continue
                self.assertFalse(children.strip())
        self.assertEqual(self.request("session/list", {})[0]["sessions"], [])
        self.request("session/prompt", prompt(sid, text("after")))
        self.assertEqual(len(self.api.requests), 2)
        visible = [m["content"] for m in self.api.requests[-1]["messages"] if m["role"] == "user"]
        self.assertEqual(visible, ["after"])


if __name__ == "__main__":
    unittest.main()
