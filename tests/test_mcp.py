"""Black-box MCP tests. All processes, profiles and model traffic are local fixtures."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(os.environ.get("MCODE_BIN", ROOT / "mcode")).resolve()
SECRET = "mcp-fixture-private-value"
NAME = "mcp__test_server__echo_with_tag"
SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
ARGUMENTS = {"text": "line one\nline two 🌲"}

# A separate temporary Python script runs under -I. It reports the received
# protocol to a local file, never executes tool arguments and never uses a network.
SERVER = r'''
import json, os, sys, time

mode = os.environ["MCP_MODE"]
secret = os.environ["FIXTURE_SECRET"]

def record(event, **fields):
    with open(os.environ["MCP_LOG"], "a", encoding="utf-8") as out:
        print(json.dumps({"pid": os.getpid(), "event": event, **fields}), file=out)

def read():
    line = sys.stdin.buffer.readline()
    if not line:
        record("eof")
        if mode == "linger":
            time.sleep(5)
        sys.exit(0)
    message = json.loads(line)
    assert message["jsonrpc"] == "2.0"
    record(message.get("method", "response"), message=message)
    return message

def write(**fields):
    raw = json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False).encode() + b"\r\n"
    if mode == "duplicate-key" and os.path.exists(os.environ["MCP_LOG"] + ".changed"):
        raw = raw.replace(b'"type": "string"', b'"type": "string", "type": "string"', 1)
    if mode == "fragment" and b"\xf0" in raw:
        cut = raw.index(b"\xf0") + 1
        sys.stdout.buffer.write(raw[:cut])
        sys.stdout.buffer.flush()
        time.sleep(0.005)
        raw = raw[cut:]
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()

if mode == "descendant":
    import fcntl, subprocess
    if "--hold-lock" in sys.argv:
        with open(os.environ["MCP_LOG"] + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            print("ready", flush=True)
            time.sleep(3)
        sys.exit(0)
    helper = subprocess.Popen([sys.executable, "-I", __file__, "--hold-lock"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    assert helper.stdout.readline().strip() == b"ready"
    helper.stdout.close()
    record("descendant_ready", child=helper.pid)

record("start", cwd=os.getcwd(), argv=sys.argv[1:],
       inherited="MCODE_API_KEY" in os.environ, secret=secret == "mcp-fixture-private-value")
init = read()
assert init["method"] == "initialize"
assert init["params"]["clientInfo"]["name"] == "mcode"
assert isinstance(init["params"]["capabilities"], dict)
if mode == "exit":
    sys.exit(17)
if mode == "timeout":
    time.sleep(5)
if mode == "bad":
    print("invalid " + secret, flush=True)
if mode == "large":
    sys.stdout.buffer.write(b" " * (1024 * 1024 + 8))
    sys.stdout.buffer.flush()
if mode == "rpc":
    write(id=init["id"], error={"code": -32000, "message": secret, "data": secret})
if mode == "fragment":
    sys.stderr.write((secret + "\n") * 20000)
    sys.stderr.flush()
    write(method="notifications/message", params={"level": "info", "data": secret})
    write(method="ping", id="server-id")
    ping = read()
    assert ping["id"] == "server-id" and ping["result"] == {}
    write(method="sampling/createMessage", id=55)
    rejected = read()
    assert rejected["id"] == 55 and rejected["error"]["code"] == -32601
if mode == "flood":
    for _ in range(150):
        write(method="notifications/message", params={"data": secret})
version = "2001-02-03" if mode == "version" else "2025-06-18"
write(id=888 if mode == "wrong-id" else init["id"], result={
    "protocolVersion": version, "capabilities": {"tools": {}},
    "serverInfo": {"name": "local fixture", "version": "1.0"}})
ready = read()
assert ready["method"] == "notifications/initialized" and "id" not in ready
schema = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
while True:
    request = read()
    method = request["method"]
    params = request["params"]
    if method == "tools/list":
        second = params.get("cursor") == "more"
        assert second or params == {}
        tool = {"name": "echo_with_tag" if second else "echo.with/tag",
                "description": "Fixture echo 🌲", "inputSchema": schema}
        if mode == "invalid-schema":
            tool["inputSchema"] = []
        changed = os.path.exists(os.environ["MCP_LOG"] + ".changed")
        if mode in ("object-order", "array-order", "nested-change"):
            nested = {"type": "string", "enum": ["day", "night"]}
            options = {"style": nested, "count": {"type": "integer", "minimum": 1}}
            if changed:
                if mode == "array-order":
                    nested["enum"].reverse()
                if mode == "nested-change":
                    options["count"]["minimum"] = 2
                options = {k: dict(reversed(list(v.items()))) for k, v in reversed(list(options.items()))}
            tool["inputSchema"] = {
                **schema, "properties": {**schema["properties"], "options": {"type": "object", "properties": options}},
            }
        elif changed and mode != "duplicate-key":
            tool["inputSchema"] = {"type": "object", "required": ["different"]}
        result = {"tools": [tool]}
        if mode == "deferred" and second:
            result["tools"].extend(dict(tool, name="item_%02d" % i,
                                        description="Sort photographs" if i == 62 else "Inspect metadata")
                                   for i in range(63))
        if mode == "many":
            result["tools"] = [dict(tool, name="t" + str(i)) for i in range(257)]
        if not second or mode == "cycle":
            result["nextCursor"] = "more"
        write(id=request["id"], result=result)
        if second and mode == "blocked-stdin":
            time.sleep(5)
    elif method == "tools/call":
        assert params["name"] in ("echo.with/tag", "echo_with_tag")
        value = "fixture-result:" + params["arguments"]["text"]
        result = {"content": [{"type": "text", "text": value}], "isError": mode == "tool-error"}
        if mode == "structured":
            result = {"content": [], "structuredContent": {"answer": value}}
        if mode == "huge-result":
            result = {"content": [{"type": "text", "text": "🌲" * 20000}]}
        write(id=request["id"], result=result)
    else:
        raise AssertionError(method)
'''


class McpTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="miniblood-mcp-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.profile = self.root / "profile"
        self.work = self.root / "workspace"
        for directory in (self.home, self.profile, self.work):
            directory.mkdir(mode=0o700)
        self.script = self.root / "fixture server.py"
        self.script.write_text(SERVER, encoding="utf-8")
        self.log = self.root / "record.jsonl"
        self.env = {
            "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/local/bin", os.defpath)),
            "HOME": str(self.home),
            "MINIMAX_DATA_DIR": str(self.profile),
            "MCODE_API_KEY": "host-only-credential",
            "MCODE_OFFLINE": "1",
            "MCODE_DISABLE_TELEMETRY": "1",
            "LANG": "C.UTF-8",
            "NO_COLOR": "1",
        }

    def spec(self, mode="normal", **overrides):
        return {
            "type": "stdio",
            "command": sys.executable,
            "args": ["-I", str(self.script), "single argument", "literal;$HOME"],
            "env": {"MCP_MODE": mode, "MCP_LOG": str(self.log), "FIXTURE_SECRET": SECRET},
            "timeout": 2500,
            "trusted": True,
            **overrides,
        }

    def configure(self, servers, file="mcp.json"):
        target = self.profile / file
        target.parent.mkdir(mode=0o700, exist_ok=True)
        target.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
        target.chmod(0o600)

    def events(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def invoke(self, *args, code=0):
        proc = subprocess.run(
            [BINARY, *args], cwd=self.work, env=self.env, input="", text=True,
            capture_output=True, timeout=8,
        )
        self.assertNotIn(SECRET, proc.stdout + proc.stderr)
        self.assertNotIn("host-only-credential", proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, code, (args, proc.stdout, proc.stderr))
        for pid in {row["pid"] for row in self.events()}:
            with self.assertRaises(ProcessLookupError, msg=f"MCP child {pid} survived {args}"):
                os.kill(pid, 0)
        return proc.stdout

    def cli(self, *args, code=0):
        return json.loads(self.invoke("mcp", *args, "--json", code=code))

    def test_passive_commands_and_named_test(self):
        self.configure({"fixture": self.spec(trusted=False), "other": self.spec()},
                       "mcp/mcp.json")
        listing = self.cli("list")
        self.assertEqual([s["name"] for s in listing["servers"]], ["fixture", "other"])
        self.assertEqual(self.cli("show", "fixture")["status"], "untrusted")
        self.assertNotIn(str(self.script), self.invoke("mcp", "show", "fixture"))
        self.assertNotIn("command", str(listing))
        self.assertIn("Usage", self.invoke("mcp", "--help"))
        self.cli("test", code=2)
        self.cli("test", "unknown", code=1)
        self.assertEqual(self.events(), [])
        result = self.cli("test", "fixture")
        self.assertEqual(result["tools"], ["echo.with/tag", "echo_with_tag"])
        self.assertEqual([r["event"] for r in self.events()],
                         ["start", "initialize", "notifications/initialized", "tools/list", "tools/list", "eof"])

    def test_profile_yaml_fragmented_messages_and_sanitized_environment(self):
        spec = self.spec("fragment", command=Path(sys.executable).name)
        (self.profile / "config.yaml").write_text(
            "mcpServers:\n  test.server: " + json.dumps(spec) + "\n", encoding="utf-8")
        (self.profile / "config.yaml").chmod(0o600)
        self.assertEqual(self.cli("show", "test.server")["status"], "ready")
        self.assertTrue(self.cli("test", "test.server")["success"])
        events = self.events()
        self.assertEqual(events[0]["cwd"], str(self.home))
        self.assertEqual(events[0]["argv"], ["single argument", "literal;$HOME"])
        self.assertFalse(events[0]["inherited"])
        self.assertTrue(events[0]["secret"])
        self.assertEqual(sum(r["event"] == "response" for r in events), 2)
        self.assertEqual(events[-1]["event"], "eof")

    def test_comment_only_profile_allows_separate_mcp_config(self):
        self.configure({"fixture": self.spec()})
        config = self.profile / "config.yaml"
        config.write_text("\n  # User preferences follow\r\n\t# none yet\n\n", encoding="utf-8")
        config.chmod(0o600)
        self.assertEqual(self.cli("list")["servers"][0]["name"], "fixture")
        self.assertTrue(self.cli("test", "fixture")["success"])
        config.write_text("# A broken document must still block startup\nmcpServers: [", encoding="utf-8")
        self.assertFalse(self.cli("test", "fixture", code=1)["success"])
        self.assertEqual(sum(r["event"] == "start" for r in self.events()), 1)

    def test_disabled_invalid_and_remote_entries_do_not_spawn(self):
        servers = {
            "disabled": self.spec(enabled=False), "builtin": self.spec(builtin=True),
            "malformed": self.spec(args=[None]), "not-trusted": self.spec(trusted="true"),
            "remote": self.spec(type="http"), "url": self.spec(url="https://invalid.invalid"),
            "relative": self.spec(command="./server"), "timeout": self.spec(timeout=-1),
            "bad-env": self.spec(env={"WRONG=KEY": "x"}),
        }
        self.configure(servers)
        for name in servers:
            with self.subTest(server=name):
                self.assertFalse(self.cli("test", name, code=1)["success"])
        self.assertEqual(self.events(), [])

    def test_project_preview_never_authorizes_a_launch(self):
        project = self.work / ".mcp.json"
        project.write_text(json.dumps({"mcpServers": {"repo": self.spec()}}), encoding="utf-8")
        self.assertEqual(self.cli("list")["servers"], [])
        item, = self.cli("list", "--project")["servers"]
        self.assertEqual(item["name"], "repo")
        self.assertFalse(item["trusted"])
        self.cli("test", "repo", code=1)
        self.cli("test", "repo", "--project", code=2)
        profile_file = self.profile / "mcp.json"
        profile_file.symlink_to(project)
        self.cli("test", "repo", code=1)
        profile_file.unlink()
        os.link(project, profile_file)
        self.cli("test", "repo", code=1)
        self.assertEqual(self.events(), [])

    def test_rejects_duplicate_sources_and_workspace_command(self):
        self.configure({"test": self.spec()})
        self.configure({"test": self.spec()}, "mcp/mcp.json")
        self.assertIn("Duplicate", self.cli("test", "test", code=1)["error"])
        (self.profile / "mcp/mcp.json").unlink()
        fake = self.work / "local-mcp"
        fake.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        fake.chmod(0o700)
        linked = self.work / "python-link"
        linked.symlink_to(sys.executable)
        self.configure({"local": self.spec(command=str(fake)), "path": self.spec(command=fake.name),
                        "link": self.spec(command=str(linked))})
        self.env["PATH"] = str(self.work) + os.pathsep + "." + os.pathsep + self.env["PATH"]
        self.assertIn("workspace", self.cli("test", "local", code=1)["error"])
        self.assertIn("PATH", self.cli("test", "path", code=1)["error"])
        self.assertIn("workspace", self.cli("test", "link", code=1)["error"])
        self.assertEqual(self.events(), [])

    def test_protocol_errors_are_bounded_and_redacted(self):
        for mode, clue in {
            "bad": "Invalid JSON", "exit": "closed stdout", "wrong-id": "mismatched",
            "version": "version", "rpc": "-32000", "large": "1 MiB", "cycle": "cursor",
            "invalid-schema": "schema", "many": "256 tools", "flood": "Too many",
        }.items():
            with self.subTest(mode=mode):
                self.configure({"bad": self.spec(mode)})
                problem = self.cli("test", "bad", code=1)
                self.assertFalse(problem["success"])
                self.assertIn(clue, problem["error"])

    def test_timeout_kills_and_reaps_the_server(self):
        self.configure({"slow": self.spec("timeout", timeout=250)})
        start = time.monotonic()
        self.assertIn("timed out", self.cli("test", "slow", code=1)["error"])
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual([r["event"] for r in self.events()], ["start", "initialize"])

    def test_eof_grace_period_is_bounded_even_after_a_valid_reply(self):
        self.configure({"slow": self.spec("linger")})
        start = time.monotonic()
        self.assertTrue(self.cli("test", "slow")["success"])
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(self.events()[-1]["event"], "eof")

    @unittest.skipUnless(os.name == "posix", "uses advisory file locks")
    def test_reaped_server_leaves_no_descendant_holding_its_lock(self):
        import fcntl

        self.configure({"fixture": self.spec("descendant")})
        self.assertTrue(self.cli("test", "fixture")["success"])
        self.assertTrue(any(r["event"] == "descendant_ready" for r in self.events()))
        # A reparented zombie can still have a PID. Check a kernel resource
        # released on exit instead, independent of how fast init reaps it.
        deadline = time.monotonic() + 0.6
        with open(str(self.log) + ".lock", "r") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        self.fail("MCP descendant outlived its server operation")
                    time.sleep(0.01)

    def test_selected_profile_and_non_regular_files(self):
        self.env.pop("MINIMAX_DATA_DIR")
        self.profile = self.home / ".minimax-testing"
        self.profile.mkdir(mode=0o700)
        self.configure({"named": self.spec()})
        self.assertEqual(self.cli("list")["servers"], [])
        self.assertEqual(self.cli("list", "--profile", "testing")["servers"][0]["name"], "named")
        for mode in (0o664, 0o646, 0o666):
            with self.subTest(mode=oct(mode)):
                (self.profile / "mcp.json").chmod(mode)
                self.assertFalse(self.cli("test", "named", "--profile", "testing", code=1)["success"])
        (self.profile / "mcp.json").unlink()
        os.mkfifo(self.profile / "mcp.json")
        self.assertFalse(self.cli("test", "named", "--profile", "testing", code=1)["success"])
        self.assertEqual(self.events(), [])

    def exec_case(self, *options, select=None, before_reply=None, explicit=False, arguments=None, calls=None,
                  active_mode=None, expected_code=0):
        """Drive the normal agent loop with a scripted loopback Chat Completions provider."""
        requests = []
        if calls is None:
            calls = [(select, ARGUMENTS if arguments is None else arguments)] if select else []

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if self.path != "/v1/chat/completions":
                    self.send_error(404)
                    return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(body)
                first = len(requests) == 1
                tool = len(requests) <= len(calls)
                message = {"role": "assistant", "content": "local-model-done"}
                if tool:
                    name, args = calls[len(requests) - 1]
                    call = {"id": "test-call" if first else f"test-call-{len(requests)}", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)}}
                    if body.get("stream"):
                        call["index"] = 0
                    message = {"role": "assistant", "tool_calls": [call]}
                if first and before_reply:
                    before_reply()
                kind = "delta" if body.get("stream") else "message"
                payload = json.dumps({
                    "id": "fixture", "model": body["model"],
                    "choices": [{"index": 0, kind: message,
                                 "finish_reason": "tool_calls" if tool else "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                })
                mime = "application/json"
                if body.get("stream"):
                    mime = "text/event-stream"
                    payload = "data: " + payload + "\n\ndata: [DONE]\n\n"
                raw = payload.encode()
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        with ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
            thread = threading.Thread(target=model.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            try:
                profile = {
                    "defaultModel": "custom_provider:fixture/local-model",
                    "custom_provider": {"fixture": {
                        "name": "Fixture", "kind": "custom", "enabled": True,
                        "api": "openai-completions",
                        "options": {"baseURL": f"http://127.0.0.1:{model.server_port}/v1",
                                    "apiKey": "loopback-only"},
                        "models": {"local-model": {}},
                    }},
                }
                if explicit or active_mode is not None:
                    profile["mcpServers"] = {"test.server": self.spec()}
                if explicit:
                    config = self.work / "project.yaml"
                    options = (*options, "--config", str(config))
                else:
                    config = self.profile / "config.yaml"
                config.write_text(json.dumps(profile), encoding="utf-8")
                config.chmod(0o600 if active_mode is None else active_mode)
                answer = self.invoke("exec", *options, "--timeout", "4s", "Use the fixture.", code=expected_code)
                if expected_code == 0:
                    self.assertIn("local-model-done", answer)
            finally:
                model.shutdown()
                thread.join()
        wire = json.dumps(requests)
        self.assertNotIn(str(self.script), wire)
        self.assertNotIn(SECRET, wire)
        self.assertNotIn("host-only-credential", wire)
        return requests

    @unittest.skipUnless(os.name == "posix", "checks POSIX profile permissions")
    def test_default_profile_rejects_writable_config_before_discovery(self):
        # Exercise the default profile loader, including permission changes
        # that happen before MCP rereads the file. Do not pass --config.
        self.env.pop("MINIMAX_DATA_DIR")
        self.profile = self.home / ".minimax"
        self.profile.mkdir(mode=0o700)
        config = self.profile / "config.yaml"
        for mode in (0o664, 0o646, 0o666):
            with self.subTest(mode=oct(mode)):
                requests = self.exec_case("--permission", "full", active_mode=mode, expected_code=3)
                self.assertEqual(requests, [])
                self.assertEqual(self.events(), [])
                self.assertEqual(config.stat().st_mode & 0o777, mode)
        requests = self.exec_case("--permission", "full", active_mode=0o644)
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertIn(NAME, {tool["function"]["name"] for tool in requests[0]["tools"]})
        self.assertEqual(sum(r["event"] == "start" for r in self.events()), 1)

    def test_exec_accepts_reordered_schema_members_and_rejects_real_changes(self):
        marker = Path(str(self.log) + ".changed")
        for mode, expected in (
            ("object-order", "fixture-result:"),
            ("array-order", "input schema changed since discovery"),
            ("nested-change", "input schema changed since discovery"),
            ("duplicate-key", "Invalid MCP tool input schema"),
        ):
            with self.subTest(mode=mode):
                self.log.unlink(missing_ok=True)
                marker.unlink(missing_ok=True)
                self.configure({"test.server": self.spec(mode)})
                requests = self.exec_case("--permission", "full", select=NAME, before_reply=marker.touch)
                self.assertIn(expected, requests[1]["messages"][-1]["content"])
                events = self.events()
                self.assertEqual(sum(r["event"] == "start" for r in events), 2)
                sent = [r["message"]["params"] for r in events if r["event"] == "tools/call"]
                self.assertEqual(sent, [{"name": "echo_with_tag", "arguments": ARGUMENTS}]
                                 if mode == "object-order" else [])

    def test_duplicate_schema_keys_are_rejected_during_initial_discovery(self):
        self.configure({"test.server": self.spec("duplicate-key")})
        Path(str(self.log) + ".changed").touch()
        requests = self.exec_case("--permission", "full")
        self.assertNotIn(NAME, {tool["function"]["name"] for tool in requests[0]["tools"]})
        self.assertTrue(any(r["event"] == "tools/list" for r in self.events()))
        self.assertFalse(any(r["event"] == "tools/call" for r in self.events()))

    def test_exec_projects_schema_and_routes_raw_tool_names(self):
        for suffix, raw_name, permission in (("", "echo_with_tag", "full"), ("_2", "echo.with/tag", "off")):
            with self.subTest(permission=permission):
                self.configure({"test.server": self.spec()})
                requests = self.exec_case("--permission", permission, select=NAME + suffix)
                self.assertEqual(len(requests), 2)
                tools = {t["function"]["name"]: t["function"] for t in requests[0]["tools"]}
                self.assertEqual(tools[NAME]["parameters"], SCHEMA)
                self.assertEqual(tools[NAME + "_2"]["description"], "Fixture echo 🌲")
                sent = [r for r in self.events() if r["event"] == "tools/call"][-1]
                self.assertEqual(sent["message"]["params"], {"name": raw_name, "arguments": ARGUMENTS})
                result = requests[1]["messages"][-1]
                self.assertEqual(result["role"], "tool")
                self.assertEqual(result["tool_call_id"], "test-call")
                self.assertIn("fixture-result:" + ARGUMENTS["text"], result["content"])

    def test_exec_does_not_start_untrusted_or_restricted_servers(self):
        (self.work / ".mcp.json").write_text(json.dumps({"mcpServers": {"repo": self.spec()}}))
        self.configure({"test.server": self.spec()})
        for options in (("--permission", "smart"), ("--permission", "read"),
                        ("--permission", "full", "--mode", "lightweight"),
                        ("--permission", "full", "--plan")):
            with self.subTest(options=options):
                requests = self.exec_case(*options)
                self.assertNotIn("mcp__", json.dumps(requests[0].get("tools")))
                self.assertEqual(self.events(), [])
        self.configure({"test.server": self.spec(trusted=False)})
        requests = self.exec_case("--permission", "full")
        self.assertNotIn("mcp__", json.dumps(requests[0].get("tools")))
        self.assertEqual(self.events(), [])
        (self.profile / "mcp.json").unlink()
        requests = self.exec_case("--permission", "full", explicit=True)
        self.assertNotIn("mcp__", json.dumps(requests[0].get("tools")))
        self.assertEqual(self.events(), [])

    def test_exec_revocation_between_discovery_and_invocation(self):
        self.configure({"test.server": self.spec()})
        requests = self.exec_case(
            "--permission", "full", select=NAME,
            before_reply=lambda: self.configure({"test.server": self.spec(trusted=False)}))
        self.assertIn(NAME, json.dumps(requests[0]["tools"]))
        self.assertIn("no longer enabled and trusted", requests[1]["messages"][-1]["content"])
        self.assertEqual(sum(r["event"] == "start" for r in self.events()), 1)
        self.assertFalse(any(r["event"] == "tools/call" for r in self.events()))

    def test_exec_rejects_changed_tool_before_sending_arguments(self):
        self.configure({"test.server": self.spec()})
        requests = self.exec_case(
            "--permission", "full", select=NAME,
            before_reply=lambda: Path(str(self.log) + ".changed").touch())
        self.assertIn("input schema changed since discovery", requests[1]["messages"][-1]["content"])
        self.assertEqual(sum(r["event"] == "start" for r in self.events()), 2)
        self.assertFalse(any(r["event"] == "tools/call" for r in self.events()))

    def test_exec_defers_large_catalog_searches_and_invokes_the_original_target(self):
        self.configure({"test.server": self.spec("deferred")})
        typed = {**ARGUMENTS, "types": [3.25, False, None, {"ok": True}]}
        calls = [
            ("tool_search", {"query": "photographs"}),
            ("tool_search", {"query": NAME.upper() + "_2"}),
            ("tool_search", {"query": "select:" + NAME + "," + NAME + "_2,missing"}),
            ("mcp_invoke", {"tool_name": NAME + "_2", "arguments_json": json.dumps(typed)}),
            ("mcp_invoke", {"tool_name": NAME, "arguments": ARGUMENTS}),
        ]
        requests = self.exec_case("--permission", "full", calls=calls)
        self.assertEqual(len(requests), len(calls) + 1)
        tools = {t["function"]["name"]: t["function"] for t in requests[0]["tools"]}
        self.assertFalse(any(name.startswith("mcp__") for name in tools))
        self.assertEqual(tools["mcp_invoke"]["parameters"]["required"], ["tool_name"])
        self.assertIn("query", tools["tool_search"]["parameters"]["properties"])
        self.assertNotIn("Sort photographs", json.dumps(requests[0]))
        replies = [r["messages"][-1]["content"] for r in requests[1:]]
        keyword, exact, selected = map(json.loads, replies[:3])
        self.assertEqual(keyword["total"], 1)
        self.assertEqual(keyword["hits"][0]["name"], "mcp__test_server__item_62")
        self.assertEqual(exact["hits"][0]["name"], NAME + "_2")
        self.assertEqual(exact["hits"][0]["input_schema"], SCHEMA)
        self.assertEqual([hit["name"] for hit in selected["hits"]], [NAME, NAME + "_2"])
        self.assertEqual(selected["not_found"], ["missing"])
        self.assertEqual(replies[3:], ["fixture-result:" + ARGUMENTS["text"]] * 2)
        events = self.events()
        self.assertEqual(sum(r["event"] == "start" for r in events), 3)
        sent = [r["message"]["params"] for r in events if r["event"] == "tools/call"]
        self.assertEqual(sent, [{"name": "echo.with/tag", "arguments": typed},
                                {"name": "echo_with_tag", "arguments": ARGUMENTS}])

    def test_exec_search_lists_pages_and_rejects_missing_names_without_spawning(self):
        self.configure({"test.server": self.spec("deferred")})
        calls = [("tool_search", args) for args in (
            {"query": "mcp__test_server"},
            {"query": "mcp__test_server__", "offset": 20, "top_k": 3},
            {"query": "mcp__no_such_server"},
            {"query": "mcp__test_server__no_such_tool"},
            {"regex": "^MCP__test_server__item_6[0-2] "},
            {"query": "item", "top_k": 0},
        )]
        requests = self.exec_case("--permission", "off", calls=calls)
        self.assertEqual(len(requests), len(calls) + 1)
        replies = [r["messages"][-1]["content"] for r in requests[1:]]
        first, second, unknown_server, unknown_tool, regex = map(json.loads, replies[:5])
        self.assertEqual((first["total"], first["returned"], first["next_offset"]), (65, 20, 20))
        self.assertEqual((second["returned"], second["next_offset"], second["omitted"]), (3, 23, 42))
        self.assertFalse({h["name"] for h in first["hits"]} & {h["name"] for h in second["hits"]})
        for result, (_, args) in zip((unknown_server, unknown_tool), calls[2:4]):
            self.assertEqual(result["hits"], [])
            self.assertEqual(result["not_found"], [args["query"]])
        self.assertEqual(regex["total"], 3)
        self.assertIn("Error:", replies[-1])
        self.assertEqual(sum(r["event"] == "start" for r in self.events()), 1)
        self.assertFalse(any(r["event"] == "tools/call" for r in self.events()))

    def test_exec_rejects_undisclosed_direct_names_and_ambiguous_indirect_calls(self):
        self.configure({"test.server": self.spec("deferred")})
        invalid = [
            {"tool_name": "read", "arguments": {"file_path": "ignored"}},
            {"tool_name": "mcp_invoke"},
            {"tool_name": "mcp__missing__unknown"},
            {"tool_name": NAME.upper()},
            {"tool_name": NAME, "arguments_json": "[]"},
            {"tool_name": NAME, "arguments_json": '{"text":"first","text":"second"}'},
            {"tool_name": NAME, "arguments_json": "{}", "arguments": {}},
            {"tool_name": NAME, "tool_ref": "ignored"},
        ]
        calls = [(NAME, ARGUMENTS)] + [("mcp_invoke", args) for args in invalid]
        requests = self.exec_case("--permission", "full", calls=calls)
        self.assertEqual(len(requests), len(calls) + 1)
        for request in requests[1:]:
            self.assertIn("Error:", request["messages"][-1]["content"])
        self.assertEqual(sum(r["event"] == "start" for r in self.events()), 1)
        self.assertFalse(any(r["event"] == "tools/call" for r in self.events()))

    def test_deferred_hooks_can_deny_the_canonical_name_and_see_typed_arguments(self):
        self.configure({"test.server": self.spec("deferred")})
        self.profile.chmod(0o700)
        hook = self.profile / "hooks.json"
        deny = "cat >blocked-input; printf '%s\\n' '{\"decision\":\"block\",\"reason\":\"fixture-veto\"}'"
        hook.write_text(json.dumps({
            "enabled": True,
            "hooks": {
                "PreToolUse": [{"matcher": NAME + "_2", "hooks": [{"type": "command", "command": deny}]}],
                "PostToolUse": [{"matcher": NAME, "hooks": [{"type": "command", "command": "cat >allowed-output"}]}],
            },
        }), encoding="utf-8")
        hook.chmod(0o600)
        typed = {**ARGUMENTS, "extra": [1, False, None]}
        requests = self.exec_case("--permission", "full", calls=[
            ("mcp_invoke", {"tool_name": NAME + "_2", "arguments_json": json.dumps(typed)}),
            ("mcp_invoke", {"tool_name": NAME, "arguments": ARGUMENTS}),
        ])
        self.assertIn("fixture-veto", requests[1]["messages"][-1]["content"])
        self.assertIn("fixture-result:", requests[2]["messages"][-1]["content"])
        before = json.loads((self.work / "blocked-input").read_text())
        after = json.loads((self.work / "allowed-output").read_text())
        self.assertEqual((before["tool_name"], before["tool_input"]), (NAME + "_2", typed))
        self.assertEqual((after["tool_name"], after["tool_input"]), (NAME, ARGUMENTS))
        self.assertIn("fixture-result:", after["tool_response"]["content"])
        sent = [r["message"]["params"] for r in self.events() if r["event"] == "tools/call"]
        self.assertEqual(sent, [{"name": "echo_with_tag", "arguments": ARGUMENTS}])
        self.assertEqual(sum(r["event"] == "start" for r in self.events()), 2)


    def test_exec_indirect_revocation_and_launch_binding(self):
        for change, expected, starts in (
            ("revoke", "no longer enabled and trusted", 1),
            ("replace", "launch settings changed since discovery", 1),
            ("reroute", "no longer enabled and trusted", 1),
            ("schema", "input schema changed since discovery", 2),
        ):
            with self.subTest(change=change):
                self.log.unlink(missing_ok=True)
                Path(str(self.log) + ".changed").unlink(missing_ok=True)
                self.configure({"test.server": self.spec("deferred")})

                def update():
                    if change == "schema":
                        Path(str(self.log) + ".changed").touch()
                    elif change == "reroute":
                        # Both raw server names normalize to test_server.
                        self.configure({"test_server": self.spec("deferred")})
                    else:
                        replacement = self.spec("deferred", trusted=change != "revoke")
                        if change == "replace":
                            replacement["args"].append("different launch")
                        self.configure({"test.server": replacement})

                requests = self.exec_case("--permission", "full", before_reply=update,
                                          select="mcp_invoke", arguments={"tool_name": NAME, "arguments": ARGUMENTS})
                self.assertIn(expected, requests[1]["messages"][-1]["content"])
                self.assertEqual(sum(r["event"] == "start" for r in self.events()), starts)
                self.assertFalse(any(r["event"] == "tools/call" for r in self.events()))


    def test_exec_isolates_broken_servers_and_reports_tool_errors(self):
        self.configure({"broken": self.spec("rpc"), "test.server": self.spec("tool-error")})
        requests = self.exec_case("--permission", "full", select=NAME)
        self.assertIn(NAME, json.dumps(requests[0]["tools"]))
        self.assertNotIn("mcp__broken__", json.dumps(requests[0]["tools"]))
        self.assertIn("Error: fixture-result:", requests[1]["messages"][-1]["content"])

    def test_exec_stalled_reader_cannot_hold_a_large_call_open(self):
        # Exceeds a normal pipe buffer. The fixture stops reading after its
        # final tools/list page, without returning the tools/call response.
        self.configure({"test.server": self.spec("blocked-stdin", timeout=600)})
        start = time.monotonic()
        requests = self.exec_case("--permission", "full", select=NAME, arguments={"text": "x" * 120000})
        self.assertLess(time.monotonic() - start, 3)
        self.assertIn("timed out", requests[1]["messages"][-1]["content"])
        self.assertFalse(any(r["event"] == "tools/call" for r in self.events()))

    def test_exec_maps_structured_content_and_bounds_large_text(self):
        for mode in ("structured", "huge-result"):
            with self.subTest(mode=mode):
                self.configure({"test.server": self.spec(mode)})
                requests = self.exec_case("--permission", "full", select=NAME)
                content = requests[1]["messages"][-1]["content"]
                if mode == "structured":
                    self.assertEqual(json.loads(content), {"answer": "fixture-result:" + ARGUMENTS["text"]})
                else:
                    self.assertLessEqual(len(content.encode()), 65536)
                    self.assertTrue(content.endswith("[truncated]"))


if __name__ == "__main__":
    unittest.main()
