"""Offline Desktop bridge checks. See docs/bridge.md for reference replay."""

import base64
import contextlib
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode
from uuid import UUID


# Preserve the npm .bin entry name. The resolved cli.js has different PPT behavior.
BIN = Path(os.environ.get("MCODE_BIN", Path(__file__).resolve().parents[1] / "mcode")).absolute()
TOKEN = "beef" * 16
PRIVATE = "bridge-private-fixture-value"
TRANSPORT = "desktopService/transport"
DESKTOP = "/minimax-desktop/api/v1/"
INIT = {"protocolVersion": 1, "capabilities": {"desktopService": {"transportProtocolVersion": 2}}}


def line(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def request(action="capabilities", **kwargs):
    return {"schema": f"minimax.ppt-preview.{action}.v1", "action": action, **kwargs}


def descriptor(port, **overrides):
    spec = {"schema": "minimax.ppt-preview.connection.v1", "host": "127.0.0.1",
            "port": port, "token": TOKEN}
    return {**spec, **overrides}


def frame(url="/mavis/health", **kwargs):
    return {"type": "request", "id": "request-1", "method": "GET", "url": url, "headers": {}, **kwargs}


def rpc(method, params=None, rid=1):
    return {"method": method, **({"id": rid} if rid is not None else {}),
            **({"params": params} if params is not None else {})}


@contextlib.contextmanager
def listener():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        sock.settimeout(12)
        yield sock


def peer(sock, parts, idle):
    client, _ = sock.accept()
    with client:
        client.settimeout(10)
        data = bytearray()
        while b"\n" not in data:
            part = client.recv(65536)
            if not part or len(data) > 256 * 1024 + 128:
                raise ValueError("Missing or oversized PPT request")
            data.extend(part)
        if idle:
            client.settimeout(40)
            if client.recv(1):
                raise ValueError("Unexpected second request")
        for part in parts:
            try:
                client.sendall(part)
            except (BrokenPipeError, ConnectionResetError):
                break
        return bytes(data)


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="miniblood-bridge-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "work"
        self.data = self.root / "data"
        self.conn = self.work / "task.json"
        for path in (self.work, self.data, self.root / "home", self.root / "tmp"):
            path.mkdir(mode=0o700)
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(self.root / "home"), "TMPDIR": str(self.root / "tmp"),
            "MINIMAX_DATA_DIR": str(self.data), "MAVIS_DATA_DIR": str(self.data), "TERM": "dumb",
            "DO_NOT_TRACK": "1", "MCODE_OFFLINE": "1", "MCODE_DISABLE_TELEMETRY": "1",
            "NO_COLOR": "1", "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CEILING_DIRECTORIES": str(self.root),
        }

    def invoke(self, *args, stdin=b"", timeout=15):
        p = subprocess.run([BIN, *args], input=stdin, env=self.env, cwd=self.work,
                           capture_output=True, timeout=timeout)
        self.assertNotIn(TOKEN.encode(), p.stdout + p.stderr)
        self.assertNotIn(PRIVATE.encode(), p.stdout + p.stderr)
        return p

    def preview(self, value, parts, *, source="json", flag="--request", idle=False):
        data = line(value)
        base = self.work
        if source == "file":
            base = self.work / "inputs"
            base.mkdir(exist_ok=True)
            (base / "request.json").write_bytes(data)
        arg = {"stdin": "-", "file": "@inputs/request.json", "json": data.decode()}[source]
        with listener() as sock, ThreadPoolExecutor(1) as pool:
            self.conn.write_bytes(line(descriptor(sock.getsockname()[1])))
            record = pool.submit(peer, sock, parts, idle)
            p = self.invoke("ppt", "preview", "--connection", self.conn, flag, arg,
                            stdin=data if source == "stdin" else b"", timeout=45 if idle else 15)
            expected = value.copy()
            if "pptx" in expected:
                expected["pptx"] = os.path.normpath(base / expected["pptx"])
            self.assertEqual(record.result(), line({"token": TOKEN, "request": expected}))
            return p

    def start(self, *args):
        self.proc = subprocess.Popen([BIN, "app-server", *args], cwd=self.work, env=self.env,
                                     stdin=-1, stdout=-1, stderr=-1, bufsize=0)
        self.pending = bytearray()
        self.addCleanup(self.close_server)

    def close_server(self):
        try:
            out, err = self.proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.communicate()
            raise
        self.assertNotIn(PRIVATE.encode(), out + err)
        self.assertEqual(self.proc.returncode, 0, err.decode(errors="replace")[:2000])
        self.assertFalse(self.pending or out, "Unexpected trailing stdout")

    def send(self, value):
        raw = memoryview(value if isinstance(value, bytes) else line(value))
        while raw:
            written = self.proc.stdin.write(raw)
            self.assertTrue(written)
            raw = raw[written:]

    def read(self):
        end = time.monotonic() + 30
        while b"\n" not in self.pending:
            ready = select.select([self.proc.stdout], [], [], max(0, end - time.monotonic()))[0]
            self.assertTrue(ready, "Timed out waiting for an app-server response")
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            self.assertTrue(chunk, "Unexpected EOF from app-server")
            self.pending.extend(chunk)
        data, _, self.pending = self.pending.partition(b"\n")
        self.assertNotIn(PRIVATE.encode(), data)
        return json.loads(data)

    def call(self, method, params=None, rid=1):
        self.send(rpc(method, params, rid))
        value = self.read()
        self.assertEqual(value["id"], rid)
        self.assertNotIn("jsonrpc", value)
        return value

    def ready(self):
        self.start("--stdio")
        result = self.call("initialize", INIT)["result"]
        self.send(rpc("initialized", rid=None))
        return result

    def route(self, url, *, rpc_id=20, status=200, **kwargs):
        request = frame(url, **kwargs)
        self.send(rpc(TRANSPORT, {"frame": request}, rpc_id))
        acknowledged = rpc_id is None
        complete = False
        sequence = 0
        data = bytearray()
        while not (acknowledged and complete):
            packet = self.read()
            if "id" in packet:
                self.assertFalse(acknowledged)
                self.assertEqual(packet, {"id": rpc_id, "result": {"accepted": True, "requestId": request["id"]}})
                acknowledged = True
                continue
            self.assertEqual(packet["method"], TRANSPORT)
            part = packet["params"]["frame"]
            self.assertEqual((part["id"], part["seq"]), (request["id"], sequence))
            if sequence == 0:
                self.assertEqual((part["type"], part["status"]), ("response-start", status))
                self.assertEqual(part["headers"]["content-type"], "application/json")
                if "trace-id" in part["headers"]:
                    UUID(part["headers"]["trace-id"])
            elif part["type"] == "stream-chunk":
                self.assertEqual(part["payload"]["encoding"], "base64")
                raw = base64.b64decode(part["payload"]["data"], validate=True)
                self.assertNotIn(PRIVATE.encode(), raw)
                data.extend(raw)
            else:
                self.assertEqual(part["type"], "stream-done")
                complete = True
            sequence += 1
        self.chunks = sequence - 2
        self.assertNotIn(PRIVATE.encode(), data)
        return json.loads(data) if data else None

    def profile(self, extra=None):
        models = {
            "alpha": {"name": "Demo Model", "limit": {"context": 65536, "output": 4096},
                      "modalities": {"input": ["text", "image"]}},
            "beta": {}, "hidden": {"enabled": False}, **(extra or {}),
        }
        cfg = {"custom_provider": {"demo": {"name": "Offline", "api": "openai-completions",
                "options": {"baseURL": "http://127.0.0.1:1/v1", "apiKey": PRIVATE},
                "models": models}}, "defaultModel": "custom_provider:demo/alpha"}
        path = self.data / "config.yaml"
        path.write_bytes(line(cfg))
        path.chmod(0o600)
        return path


class ContractTests(Fixture):
    """Run unchanged with either native mcode or a network-isolated reference."""

    @unittest.skipUnless(sys.platform == "linux", "the published app command launches Desktop elsewhere")
    def test_linux_desktop(self):
        p = self.invoke("app", "nonexistent")
        self.assertEqual((p.returncode, p.stdout), (3, b""))
        self.assertEqual(p.stderr, b"MiniMax Code Desktop is available on macOS and Windows only; linux is not supported.\n")

    def test_ppt_envelope_input_modes_and_task_error(self):
        reply = line({"ok": True, "result": {"message": "a 🦊"}})
        split = reply.index(b"\xf0") + 2
        for source, flag in [("json", "--request"), ("file", "--input"), ("stdin", "--request")]:
            with self.subTest(source=source):
                p = self.preview(request(), [reply[:split], reply[split:] + b"bad\n"], source=source, flag=flag)
                self.assertEqual((p.returncode, p.stdout, p.stderr), (0, line({"message": "a 🦊"}), b""))
        value = request("publish", requestId="req", artifactId="a", generationId="g",
                        baseRevision=0, pptx="not-opened.pptx",
                        pages=[{"pageId": "p", "sourceSlide": 1, "contentState": "draft"}])
        for source in ("json", "file"):
            p = self.preview(value, [line({"ok": False, "error": {"message": "peer failure"}})], source=source)
            self.assertEqual((p.returncode, p.stdout, p.stderr), (1, b"", b"peer failure\n"))

    def test_ppt_lifecycle_requests(self):
        # The peer only records frames and replies. It never opens a deck.
        ids = {"requestId": "r", "artifactId": "a", "generationId": "g"}
        actions = [
            request("start", requestId="r", artifactKey="new", title="Example", expectedPages=1),
            request("start", requestId="r", artifactId="a", previousGenerationId="g"),
            request("start", requestId="r", adoptArtifactId="a", expectedGenerationId="g", expectedRevision=0),
            request("progress", **ids, phase="drafting", message="Writing"),
            request("complete", **ids, snapshotId="snap", expectedRevision=1),
            request("cancel", **ids),
            request("status", queryRequestId="r"),
            request("list"),
            request("events", eventCursor=0),
        ]
        for value in actions:
            with self.subTest(value=value):
                p = self.preview(value, [line({"ok": True, "result": value["action"]})])
                self.assertEqual((p.returncode, p.stdout, p.stderr), (0, line(value["action"]), b""))

    def test_ppt_byte_limit_and_large_round_trip(self):
        for size in (262144, 262145):
            data = line(request("status")).ljust(size, b" ")
            (self.work / "padded.json").write_bytes(data)
            expected = (b"ENOENT: no such file or directory, open 'missing'\n" if size == 262144
                        else b"PPT request exceeds limits\n")
            for arg in ("@padded.json", "-"):
                with self.subTest(size=size, arg=arg):
                    p = self.invoke("ppt", "preview", "--connection", "missing", "--request", arg,
                                    stdin=data if arg == "-" else b"")
                    self.assertEqual((p.returncode, p.stdout, p.stderr), (1, b"", expected))
        pages = [{"pageId": f"p{i}", "sourceSlide": i, "contentState": "ready", "title": "a" * 1024}
                 for i in range(1, 201)]
        value = request("publish", requestId="r", artifactId="a", generationId="g", baseRevision=0,
                        pptx="one/../two.pptx", pages=pages)
        result = {"a": "動画🦊" * 150000}
        data = line({"ok": True, "result": result})
        parts = [data[i:i + 65533] for i in range(0, len(data), 65533)]
        p = self.preview(value, parts, source="file")
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, line(result), b""))

    def test_ppt_validation_precedes_connection(self):
        for value, error in [
            (request("status", sessionId="a"), "Unknown request field"),
            (request("start"), "Write requests require requestId"),
            (request("events", eventCursor=-1), "Expected a nonnegative integer"),
            (request("unknown"), "Unknown preview action"),
            ({"schema": "other", "action": "status"}, "Unsupported PPT preview schema"),
        ]:
            with self.subTest(error=error):
                p = self.invoke("ppt", "preview", "--connection", "missing", "--request", json.dumps(value))
                self.assertEqual((p.returncode, p.stdout, p.stderr), (1, b"", (error + "\n").encode()))

    def test_handshake_and_protocol_errors(self):
        self.start("--stdio")
        self.send(b"bad json\n[]\r\n{}\n")
        for code in (-32700, -32600, -32600):
            packet = self.read()
            self.assertIsNone(packet["id"])
            self.assertEqual(packet["error"]["code"], code)
        self.assertEqual(self.call("ping")["error"]["code"], -32002)
        for version, reason in [(None, "clientProtocolMissing"), (0, "clientProtocolInvalid"),
                                ("1", "clientProtocolInvalid"), (2, "serverProtocolTooOld")]:
            error = self.call("initialize", {"protocolVersion": version})["error"]
            self.assertEqual((error["code"], error["data"]["reason"]), (-32005, reason))
        for version, reason in [(1, "clientTransportProtocolTooOld"), (3, "serverTransportProtocolTooOld")]:
            params = {**INIT, "capabilities": {"desktopService": {"transportProtocolVersion": version}}}
            error = self.call("initialize", params)["error"]
            self.assertEqual((error["code"], error["data"]["reason"]), (-32004, reason))
        error = self.call("initialize", {"clientInfo": {"version": 4}})["error"]
        self.assertEqual((error["code"], error["data"]["clientVersion"]), (-32005, 4))
        info = self.call("initialize", INIT, "intro")["result"]
        self.assertEqual(info["protocolVersion"], 1)
        self.assertEqual(info["workspaceDir"], str(self.work))
        self.assertEqual(info["serverInfo"]["name"], "mcode-app-server")
        caps = info["capabilities"]["desktopService"]
        self.assertEqual(caps["transportProtocolVersion"], 2)
        self.assertEqual(caps["negotiatedBinaryPayloadEncoding"], "base64")
        self.assertEqual(self.call("initialize", INIT)["error"]["code"], -32003)
        self.assertEqual(self.call(TRANSPORT)["error"], {
            "code": -32002, "message": "Send the initialized notification before app-server requests."})
        self.send(rpc("initialized", rid=None))
        self.assertEqual(self.call("unknown")["error"], {
            "code": -32601, "message": "Unknown app-server method: unknown"})

    def test_wire_frames_and_paths(self):
        self.ready()
        self.assertEqual(self.route("/mavis/health", streamWindow=1), {"status": "ok", "runtime": "local-runtime"})
        version = {"version": "local-runtime", "latestVersion": None, "updateAvailable": False, "updateCommand": ""}
        self.assertEqual(self.route("/mavis/api/version", rpc_id=None), version)
        self.assertEqual(self.route("/archon/api/v1/version?local=1"), version)
        self.assertIsNone(self.route("/unrelated", status=404))
        self.assertEqual(self.route("/mavis/api/no-such-route?x=1", status=404),
                         {"error": "Local runtime route not found: /no-such-route"})
        self.assertEqual(self.route(DESKTOP + "projects"), {"projects": [], "has_more": False})
        self.assertEqual(self.route(DESKTOP + "projects?limit=ten", status=500),
                         {"code": 500, "key": "INTERNAL_ERROR", "message": "internal error"})
        self.assertEqual(self.route(DESKTOP + "agent/main/session"), {"sessions": [], "has_more": False})
        self.assertEqual(self.route(DESKTOP + "session/missing", status=404),
                         {"code": 404, "key": "SESSION_NOT_FOUND", "message": "Session not found: missing"})

    def test_invalid_transport_and_control_frames(self):
        self.ready()
        for bad, msg in [
            (None, "DesktopService frame must be an object."),
            ({"type": "abort", "id": "x", "reason": 2}, "Invalid DesktopService abort frame."),
            ({"type": "stream-credit", "id": "x", "credits": 257}, "Invalid DesktopService stream-credit frame."),
            (frame(streamWindow=0), "DesktopService request frame must contain a valid id, method, url, and headers."),
            (frame(headers={"a": 3}), "DesktopService request frame must contain a valid id, method, url, and headers."),
            (frame(body=[]), "DesktopService body must be text or a base64 payload."),
            (frame(body={"encoding": "base64", "data": "YR=="}), "DesktopService body contains invalid base64."),
        ]:
            with self.subTest(bad=bad):
                self.assertEqual(self.call(TRANSPORT, {"frame": bad})["error"], {"code": -32602, "message": msg})
        for control in [{"type": "abort"}, {"type": "stream-credit", "credits": 256}]:
            self.assertEqual(self.call(TRANSPORT, {"frame": {"id": "ended", **control}})["result"],
                             {"accepted": True, "requestId": "ended"})
        self.send(rpc(TRANSPORT, {"frame": frame(body={"encoding": "base64", "data": "YQ=="})}))
        self.assertEqual(self.read()["params"]["frame"], {"type": "stream-error", "id": "request-1", "seq": 1,
                                                          "message": "Request with GET/HEAD method cannot have body."})
        self.assertEqual(self.read()["result"], {"accepted": True, "requestId": "request-1"})

    def test_minimax_logical_model_identity(self):
        path = self.profile()
        doc = json.loads(path.read_bytes())
        doc.update(minimax_api={"apiKey": PRIVATE}, minimaxModelSource="minimax_api_key",
                   defaultModel="minimax/MiniMax-M3")
        path.write_bytes(line(doc))
        self.ready()
        for url, prefix in [("/mavis/api/models", "camel"), (DESKTOP + "models/list", "snake")]:
            chosen, = [item for item in self.route(url)["models"] if item["selected"]]
            keys = ("providerId", "modelId", "modelConfigId", "providerKind", "providerName")
            if prefix == "snake":
                keys = ("provider_id", "model_id", "model_config_id", "provider_kind", "provider_name")
            self.assertEqual([chosen[key] for key in keys], [
                "minimax", "MiniMax-M3", "minimax/MiniMax-M3", "minimax-api-key", "MiniMax"])
            for key in ("apiFormat", "api_format", "hasApiKey", "has_api_key", "baseUrl", "base_url"):
                self.assertNotIn(key, chosen)

    def test_custom_model_projection(self):
        self.profile()
        self.ready()
        entries = self.route("/mavis/api/models")["models"]
        demo = [item for item in entries if item["providerId"] == "custom_provider:demo"]
        self.assertEqual([item["modelId"] for item in demo], ["alpha", "beta"])
        self.assertEqual(demo[0], {"providerId": "custom_provider:demo", "modelId": "alpha",
                         "modelConfigId": "custom_provider:demo/alpha", "displayName": "Demo Model",
                         "enabled": True, "selected": True, "providerSource": "custom_provider",
                         "providerKind": "custom", "providerName": "Offline", "apiFormat": "openai-completions",
                         "contextLimit": 65536, "defaultContextLimit": 65536, "maxOutputTokens": 4096,
                         "modalities": {"input": ["text", "image"]}})
        desktop = self.route(DESKTOP + "models/list")["models"]
        demo = [item for item in desktop if item["provider_id"] == "custom_provider:demo"]
        self.assertEqual([item["model_config_id"] for item in demo],
                         ["custom_provider:demo/alpha", "custom_provider:demo/beta"])
        self.assertNotIn("api_format", demo[0])


class NativeTests(Fixture):
    def seed_sessions(self, models=None):
        # Same versioned index as the native session store. No live CLI profile.
        h = 14695981039346656037
        for b in os.fsencode(self.work):
            h = ((h ^ b) * 1099511628211) & ((1 << 64) - 1)
        directory = self.data
        for name in ("miniblood", "sessions", f"{h:016x}"):
            directory /= name
            directory.mkdir(mode=0o700)
        for i, sid in enumerate(["first", "second", "fork", "archived", "mismatch"], 1):
            record = {"version": 1, "id": sid, "cwd": str(self.work), "revision": 1,
                      "title": f"Saved {sid}", "createdAt": i, "updatedAt": i,
                      "model": "custom_provider:demo/beta", "planText": PRIVATE,
                      "messages": [{"role": "user", "content": PRIVATE}]}
            if models and sid in models:
                record["model"] = models[sid]
            if sid == "fork":
                record["parentId"] = "second"
            if sid == "archived":
                record["archived"] = True
            if sid == "mismatch":
                record["cwd"] = str(self.root / "elsewhere")
            (directory / f"{sid}.json").write_bytes(line(record))

    def test_workspace_metadata_paging_and_read_only_projection(self):
        config = self.profile()
        config.chmod(0o644)
        self.seed_sessions()

        def files():
            return {p: (p.stat().st_mode, p.read_bytes()) for p in self.data.rglob("*") if p.is_file()}

        before = files()
        info = self.ready()
        caps = info["capabilities"]
        self.assertEqual(caps["transports"], ["stdio"])
        self.assertEqual(caps["methods"], [TRANSPORT])
        self.assertFalse(caps["auth"]["credentialTransfer"])
        self.assertEqual(self.call("account/read")["error"]["code"], -32601)
        projects = self.route(DESKTOP + "projects?session_limit=1")
        group, = projects["projects"]
        self.assertFalse(projects["has_more"])
        self.assertEqual(group["project"]["workspace_dir"], str(self.work))
        self.assertEqual(group["project"]["session_count"], 2)
        self.assertTrue(group["has_more_sessions"])
        node, = group["sessions"]
        self.assertEqual(node["session"]["session_id"], "second")
        self.assertEqual(node["child_sessions"][0]["session_id"], "fork")
        query = urlencode({"workspace_dir": str(self.work), "cursor": group["next_session_cursor"]})
        rest = self.route(DESKTOP + "project/sessions?" + query)
        self.assertFalse(rest["has_more"])
        self.assertEqual(rest["sessions"][0]["session"]["session_id"], "first")
        for path in ["sidebar/session/tree", "agent/main/session/tree"]:
            tree = self.route(DESKTOP + path)
            self.assertEqual(len(tree["sessions"]), 2)
        flat = self.route(DESKTOP + "agent/mavis/session?offset=1&limit=1")
        self.assertEqual(flat["sessions"][0]["agent_name"], "mavis")
        self.assertEqual(flat["sessions"][0]["session_id"], "second")
        self.assertEqual(self.route(DESKTOP + "agent/other/session")["sessions"], [])
        self.assertEqual(self.route(DESKTOP + "projects?agent_name=other"), {"projects": [], "has_more": False})
        for agent in ("main", "mavis"):
            projects = self.route(DESKTOP + f"projects?agent_name={agent}&session_limit=0")
            group, = projects["projects"]
            self.assertEqual(group["project"]["session_count"], 2)
            self.assertEqual(group["sessions"], [])
            self.assertTrue(group["has_more_sessions"])
        self.assertEqual(self.route(DESKTOP + "session/fork")["session"]["parent_session_id"], "second")
        for hidden in ["archived", "mismatch"]:
            self.assertEqual(self.route(DESKTOP + "session/" + hidden, status=404)["key"], "SESSION_NOT_FOUND")
        self.assertEqual(self.route(DESKTOP + "project/sessions?workspace_dir=/somewhere", status=404)["key"],
                         "PROJECT_NOT_FOUND")
        self.assertEqual(self.route(DESKTOP + "project/sessions", status=400)["key"], "PROJECT_REQUIRED")
        self.assertEqual(self.route(DESKTOP + "session/first/message", status=404),
                         {"error": "Local runtime route not found: /minimax-desktop/api/v1/session/first/message"})
        models = self.route("/mavis/api/models?sessionId=first")["models"]
        self.assertEqual([m["modelId"] for m in models if m["selected"]], ["beta"])
        self.assertEqual(before, files())

    def test_session_model_variants_and_logical_provider(self):
        path = self.profile({"family/name": {}})
        doc = json.loads(path.read_bytes())
        doc.update(minimax_api={"apiKey": PRIVATE}, minimaxModelSource="minimax_api_key")
        path.write_bytes(line(doc))
        choices = {"first": "custom_provider:demo/beta", "second": "custom_provider:demo/family/name",
                   "fork": "minimax/MiniMax-M3"}
        self.seed_sessions({sid: key + "#thinking" for sid, key in choices.items()})
        self.ready()
        for sid, key in choices.items():
            with self.subTest(sid=sid):
                pid, mid = key.split("/", 1)
                detail = self.route(DESKTOP + "session/" + sid)["session"]
                self.assertEqual(detail["effective_model"], key)
                self.assertEqual(detail["effective_model_variant"], "thinking")
                self.assertEqual(detail["model"], {"provider_id": pid, "model_id": mid, "variant": "thinking"})
                for url, names in [
                    ("/mavis/api/models?sessionId=", ("providerId", "modelId", "modelConfigId")),
                    (DESKTOP + "models/list?session_id=", ("provider_id", "model_id", "model_config_id")),
                ]:
                    chosen, = [item for item in self.route(url + sid)["models"] if item["selected"]]
                    self.assertEqual([chosen[name] for name in names], [pid, mid, key])
                    self.assertEqual(chosen["variant"], "thinking")
        # A change in the configured source cannot pin a logical session to a saved API key.
        doc["minimaxModelSource"] = "token_plan"
        path.write_bytes(line(doc))
        models = self.route("/mavis/api/models?sessionId=fork")["models"]
        self.assertFalse(any(item["selected"] or item["providerKind"] == "minimax-api-key" for item in models))

    def test_startup_scope_and_invalid_profile(self):
        config = self.profile()
        config.write_bytes(b"malformed: [\n")
        alternate = self.root / "scoped"
        alternate.mkdir()
        self.start("--foreground", "--listen=stdio://", "--data-dir", self.data, "--workspace", alternate)
        info = self.call("initialize", INIT)["result"]
        self.assertEqual(info["workspaceDir"], str(alternate))
        self.assertEqual(info["environment"]["dataDir"], str(self.data))
        self.send(rpc("initialized", rid=None))
        self.assertEqual(self.route("/mavis/api/models", status=500), {"error": "Provider settings are unavailable."})
        self.assertEqual(self.route("/mavis/health")["status"], "ok")

    @unittest.skipUnless(os.name == "posix", "POSIX active-profile checks")
    def test_unsafe_active_profile_is_not_read_or_repaired(self):
        path = self.profile()
        original = path.read_bytes()
        path.chmod(0o664)
        self.ready()
        unavailable = {"error": "Provider settings are unavailable."}
        self.assertEqual(self.route("/mavis/api/models", status=500), unavailable)
        self.assertEqual(path.stat().st_mode & 0o777, 0o664)
        path.chmod(0o600)
        alias = self.data / "copy"
        os.link(path, alias)
        self.assertEqual(self.route("/mavis/api/models", status=500), unavailable)
        alias.unlink()
        path.rename(alias)
        path.symlink_to(alias)
        self.assertEqual(self.route("/mavis/api/models", status=500), unavailable)
        self.assertTrue(path.is_symlink())
        self.assertEqual(alias.read_bytes(), original)
        self.assertEqual(alias.stat().st_mode & 0o777, 0o600)
        path.unlink()
        alias.rename(path)
        self.assertTrue(self.route("/mavis/api/models")["models"])

    def test_reject_unsupported_server_modes(self):
        # The published CLI implements daemon launch. Never invoke that mode on it.
        if b"-blood." not in self.invoke("--version").stdout:
            self.skipTest("launch-mode checks require the native CLI")
        for args in [("daemon",), ("proxy",), ("--listen", "unix:///unused"),
                     ("--auth-mode", "desktop"), ("--workspace", "missing")]:
            p = self.invoke("app-server", *args)
            self.assertEqual((p.returncode, p.stdout), (1, b""), args)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_partial_utf8_multiple_lines_and_oversize_recovery(self):
        self.ready()
        raw = line(rpc("unknown 🦊", rid="π"))
        cut = raw.index(b"\xf0") + 2
        self.send(raw[:cut])
        self.assertFalse(select.select([self.proc.stdout], [], [], 0.05)[0])
        self.send(raw[cut:] + b"\r\n\xff\n" + line(rpc("ping", rid=7)))
        self.assertEqual(self.read()["id"], "π")
        self.assertEqual(self.read()["error"]["code"], -32700)
        self.assertEqual(self.read()["id"], 7)
        limit = 16 * 1024 * 1024
        self.send(b"x" * (limit + 1) + b"\n" + line(rpc("after", rid=8)))
        self.assertEqual(self.read(), {"id": None, "error": {
            "code": -32600, "message": "Message exceeds the 16777216-byte app-server limit.",
            "data": {"sizeBytes": limit + 1, "maxMessageBytes": limit}}})
        self.assertEqual(self.read()["id"], 8)

    def test_no_forwarding_or_generic_files(self):
        self.ready()
        with listener() as sock:
            url = f"http://127.0.0.1:{sock.getsockname()[1]}/mavis/health"
            self.assertEqual(self.route(url)["runtime"], "local-runtime")
            self.assertFalse(select.select([sock], [], [], 0.1)[0])
        self.assertIsNone(self.route("file:///mavis/health", status=404))
        self.assertIsNone(self.route("/mavis/api/%2e%2e/config", status=404))
        self.assertEqual(self.route("/mavis/api/fs?path=../../data", status=404)["error"],
                         "Local runtime route not found: /fs")
        self.assertEqual(self.route("/mavis/api/models", method="POST", body="{}", status=404)["error"],
                         "Local runtime route not found: /models")
        self.assertEqual(list(self.data.iterdir()), [])

    def test_finite_multichunk_response_with_one_credit(self):
        self.profile({f"m{i}": {"name": "🦊" * 50} for i in range(225)})
        self.ready()
        models = self.route("/mavis/api/models", streamWindow=1)["models"]
        self.assertGreater(self.chunks, 1)
        last = next(item for item in models if item["modelId"] == "m224")
        self.assertEqual(last["displayName"], "🦊" * 50)

    def test_connection_rules_prevent_network_io(self):
        with listener() as sock:
            good = descriptor(sock.getsockname()[1])
            for patch in [{"host": "localhost"}, {"host": "::1"}, {"host": "127.0.0.2"}, {"host": "127.0.0.1 "},
                          {"token": TOKEN.upper()}, {"token": TOKEN[:-1]}, {"token": None}, {"port": 0},
                          {"port": 65536}, {"port": "9000"}, {"port": 3.5}, {"schema": "unknown"}]:
                self.conn.write_bytes(line({**good, **patch}))
                p = self.invoke("ppt", "preview", "--connection", self.conn, "--input", json.dumps(request()))
                self.assertEqual((p.returncode, p.stderr), (1, b"Invalid current-task PPT connection\n"), patch)
            self.conn.write_bytes(line(good).replace(b'{"schema"', b'{"host":"localhost","schema"'))
            p = self.invoke("ppt", "preview", "--connection", self.conn, "--request", json.dumps(request()))
            self.assertEqual(p.returncode, 1)
            self.assertFalse(select.select([sock], [], [], 0.1)[0])

    def test_bounded_input_and_regular_files_only(self):
        arguments = ("ppt", "preview", "--connection", self.conn)
        self.conn.write_bytes(b"x" * (65536 + 1))
        p = self.invoke(*arguments, "--request", json.dumps(request()))
        self.assertEqual(p.returncode, 1)
        self.assertIn(b"bounded regular file", p.stderr)
        p = self.invoke(*arguments, "--input", "-", "--request", "{}")
        self.assertEqual(p.stderr, b"Specify exactly one of --request or --input\n")
        if os.name == "posix":
            os.mkfifo(self.work / "fifo")
            (self.work / "link").symlink_to(self.conn)
            for path in ("fifo", "link"):
                p = self.invoke(*arguments, "--input", "@" + path, timeout=3)
                self.assertEqual(p.returncode, 1)
                self.assertIn(b"bounded regular file", p.stderr)

    def test_closed_malformed_oversized_and_token_echo_replies(self):
        for parts, reason in [
            ([b'{"ok":true,"result":0}'], b"closed before a response"),
            ([b"not a response\n"], b"Invalid JSON"),
            ([b" " * (16 * 1024 * 1024 + 1)], b"16 MiB limit"),
            ([line({"ok": True})], b"Missing PPT result"),
            ([line({"ok": True, "result": TOKEN})], b"exposed the connection token"),
            ([line({"ok": False, "error": {"message": TOKEN}})], b"PPT request failed"),
            ([line({"ok": False, "error": {"message": "a" * 4080 + TOKEN}})], b"PPT request failed"),
        ]:
            with self.subTest(reason=reason):
                p = self.preview(request(), parts)
                self.assertEqual((p.returncode, p.stdout), (1, b""))
                self.assertIn(reason, p.stderr)

    @unittest.skipUnless(os.environ.get("MCODE_BRIDGE_SLOW") == "1", "opt in to a real 35-second timeout")
    def test_idle_task_deadline(self):
        start = time.monotonic()
        p = self.preview(request(), [], idle=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn(b"PPT request timed out", p.stderr)
        self.assertGreaterEqual(time.monotonic() - start, 34)
        self.assertLess(time.monotonic() - start, 42)


if __name__ == "__main__":
    unittest.main()
