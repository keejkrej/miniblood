"""Loopback-only CLI tests for the opt-in web tools. MCODE_BIN overrides ./mcode."""

import json
import os
from pathlib import Path
import pty
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

sys.dont_write_bytecode = True
if __package__:
    from .workflows.model import KEY, Model
else:
    from workflows.model import KEY, Model


BINARY = Path(os.environ.get("MCODE_BIN", Path(__file__).resolve().parents[1] / "mcode")).resolve()
FETCH = "web_fetch"
SEARCH = "web_search"
HIDDEN = "fixture-private-value"
HTML = """<!DOCTYPE html>
<html><head><title>Welcome &amp; 🌲</title><style>body{display:none}</style></head>
<body><p data-hint="a > b">Read <b>this</b>&nbsp;first.</p>
<script>if (a < 2) { alert('secret-script') }</script><!-- omitted -->
<p>Next &#x65E5;&#26412;.</p></body></html>""".encode()


class Site(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def serve(self):
        self.server.requests.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}))
        path = urlsplit(self.path).path
        if path == "/slow":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.server.waiting.set()
            self.connection.settimeout(6)
            try:
                if not self.connection.recv(1):
                    self.server.disconnected.set()
            except ConnectionResetError:
                self.server.disconnected.set()
            except TimeoutError:
                pass
            return
        if path == "/hints":
            self.wfile.write(b"HTTP/1.1 103 Early Hints\r\nContent-Type: image/png\r\n\r\n")
        if path in {"/redirect", "/elsewhere", "/search-redirect"}:
            self.send_response(302)
            self.send_header("Location", self.server.redirect + "/private")
            self.end_headers()
            return
        if path == "/service/search":
            data = json.dumps(self.server.payload).encode()
            mime = "application/json; charset=utf-8"
        else:
            mime, data = self.server.pages.get(path, ("text/plain", b"fixture page"))
        self.send_response(404 if path == "/missing" else 200)
        if mime:
            self.send_header("Content-Type", mime)
        self.send_header("Set-Cookie", f"sid={HIDDEN}")
        if path == "/chunked":
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            if path == "/chunked":
                for start in range(0, len(data), 16384):
                    part = data[start:start + 16384]
                    self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
            else:
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # Oversized downloads must close early.
            pass

    do_GET = serve
    do_HEAD = serve


class Web(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="miniblood-web-test-")
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.work = home / "repo"
        self.work.mkdir()
        profile = home / "profile"
        profile.mkdir(mode=0o700)
        self.model = Model()
        self.addCleanup(self.model.close)
        config = profile / "config.yaml"
        config.write_text(self.model.config(), encoding="utf-8")
        config.chmod(0o600)
        (home / ".curlrc").write_text(f'header = "X-From-Curlrc: {HIDDEN}"\n')
        (home / ".netrc").write_text(f"machine 127.0.0.1 login demo password {HIDDEN}\n")
        self.env = {
            "PATH": os.defpath, "LANG": "C.UTF-8", "HOME": str(home), "TERM": "xterm",
            "NO_COLOR": "1", "MINIMAX_DATA_DIR": str(profile), "MCODE_DISABLE_TELEMETRY": "1",
            "ALL_PROXY": self.model.origin, "NO_PROXY": "127.0.0.1", "MCODE_API_KEY": HIDDEN,
        }
        site = self.site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        self.origin = f"http://127.0.0.1:{site.server_port}"
        self.endpoint = self.origin + "/service/search"
        site.requests = []
        site.waiting = threading.Event()
        site.disconnected = threading.Event()
        site.redirect = self.origin
        site.payload = {"results": [
            {"url": "https://docs.test/first", "title": "First <b>hit</b>", "content": "A &amp; B 🌲"},
            {"url": "https://docs.test/second", "title": "Next", "content": "Two"},
        ], "answers": [HIDDEN]}
        site.pages = {
            "/html": ("text/HTML; charset=UTF-8", HTML),
            "/json": ("application/ld+json", b'{"value":3}'),
            "/binary": ("application/octet-stream", HIDDEN.encode()),
            "/invalid": ("text/plain", b"\xff"),
            "/nul": ("text/plain", b"a\0b"),
            "/unknown": (None, b"not displayed"),
            "/missing": ("text/plain", HIDDEN.encode()),
        }
        thread = threading.Thread(target=site.serve_forever, args=(.02,), daemon=True)
        thread.start()
        self.addCleanup(site.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(site.shutdown)

    def script(self, name, args):
        self.requests = []

        def reply(request):
            self.requests.append(request)
            if name and len(self.requests) == 1:
                return {"id": "web-call", "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
            return "finished"

        self.model.script = reply

    def invoke(self, name=None, args=None, *, permission="full", options=(), timeout="5s", code=0):
        self.script(name, args)
        result = subprocess.run(
            [BINARY, "exec", "--permission", permission, "--timeout", timeout, *options, "Check the fixture."],
            cwd=self.work, stdin=subprocess.DEVNULL, env=self.env, capture_output=True, text=True, timeout=9,
        )
        self.assertIsNone(self.model.error)
        self.assertEqual(result.returncode, code, result)
        self.assertNotIn(HIDDEN, result.stdout + result.stderr)
        self.assertNotIn(KEY, result.stdout + result.stderr)
        if code:
            return
        self.assertIn("finished", result.stdout)
        self.assertEqual(len(self.requests), 2 if name else 1)
        self.definitions = {t["function"]["name"]: t["function"] for t in self.requests[0].get("tools", [])}
        if name:
            message = self.requests[1]["messages"][-1]
            self.assertEqual((message["role"], message["tool_call_id"]), ("tool", "web-call"))
            self.assertNotIn(HIDDEN, message["content"])
            return message["content"]

    def fetch(self, path, **kwargs):
        self.env["MCODE_WEB_ORIGINS"] = self.origin
        return self.invoke(FETCH, {"url": self.origin + path, **kwargs})

    def test_schemas_and_independent_opt_in(self):
        self.invoke()
        self.assertFalse({FETCH, SEARCH} & self.definitions.keys())
        self.env.update(MCODE_WEB_ORIGINS=self.origin + "/bad", MCODE_SEARCH_URL=self.endpoint + "?key=x")
        self.invoke()
        self.assertFalse({FETCH, SEARCH} & self.definitions.keys())
        self.env["MCODE_WEB_ORIGINS"] = self.origin
        self.invoke()
        self.assertNotIn(SEARCH, self.definitions)
        fetch = self.definitions[FETCH]["parameters"]
        self.assertEqual(fetch["required"], ["url"])
        self.assertEqual(set(fetch["properties"]), {"url", "method"})
        self.assertEqual(fetch["properties"]["method"]["enum"], ["GET", "HEAD"])
        del self.env["MCODE_WEB_ORIGINS"]
        self.env["MCODE_SEARCH_URL"] = self.endpoint
        self.invoke()
        self.assertNotIn(FETCH, self.definitions)
        search = self.definitions[SEARCH]["parameters"]
        self.assertEqual(search["required"], ["query"])
        self.assertEqual(set(search["properties"]), {"query", "count", "search_type", "freshness"})
        self.assertNotIn(self.endpoint, json.dumps(self.requests))
        self.assertEqual(self.site.requests, [])

    def test_unavailable_modes_and_undisclosed_calls(self):
        self.invoke(FETCH, {"url": self.origin + "/private"})
        self.invoke(SEARCH, {"query": "blocked"})
        self.env.update(MCODE_WEB_ORIGINS=self.origin, MCODE_SEARCH_URL=self.endpoint)
        for permission, options in [
            ("read", ()), ("smart", ()), ("full", ("--plan",)),
            ("off", ("--sandbox=read-only",)), ("full", ("--sandbox=workspace-write",)),
            ("full", ("--mode=lightweight",)),
        ]:
            with self.subTest(permission=permission, options=options):
                self.invoke(permission=permission, options=options)
                self.assertFalse({FETCH, SEARCH} & self.definitions.keys())
        self.invoke(FETCH, {"url": self.origin + "/private"}, permission="read")
        self.assertEqual(self.site.requests, [])

    def test_only_the_launch_environment_can_grant_web_access(self):
        (self.work / ".env").write_text(
            f"MCODE_WEB_ORIGINS={self.origin}\nMCODE_SEARCH_URL={self.endpoint}\n")
        (self.work / ".minimax").mkdir()
        (self.work / ".minimax" / "config.yaml").write_text(
            f"webOrigins: {self.origin}\nsearchURL: {self.endpoint}\n")
        self.invoke(FETCH, {"url": self.origin + "/private"})
        self.assertFalse({FETCH, SEARCH} & self.definitions.keys())
        self.assertEqual(self.site.requests, [])

    def test_trusted_guard_can_veto_an_advertised_request(self):
        hook = Path(self.env["MINIMAX_DATA_DIR"]) / "hooks.json"
        hook.write_text(json.dumps({"enabled": True, "hooks": {"PreToolUse": [{
            "matcher": FETCH, "hooks": [{"type": "command", "command": "echo veto-web >&2; exit 2"}],
        }]}}))
        hook.chmod(0o600)
        self.assertIn("veto-web", self.fetch("/private"))
        self.assertIn(FETCH, self.definitions)
        self.assertEqual(self.site.requests, [])

    def test_exact_origin_and_rejected_arguments(self):
        self.env["MCODE_WEB_ORIGINS"] = self.origin
        port = self.site.server_port
        for url in [
            self.model.origin + "/private", f"http://@127.0.0.1:{port}/private",
            f"http://user:pass@127.0.0.1:{port}/private", self.origin + "/a?api_key=no",
            self.origin + "/bad%escape", self.origin + "/a\n", self.origin + "/a#frag",
            self.origin + "/%00", self.origin + "/%0d%0a", self.origin + "/x" * 8192,
        ]:
            self.assertIn("Error", self.invoke(FETCH, {"url": url}))
        for invalid in [{"method": "POST"}, {"headers": {}}, {"method": None}, {"url": 5}, {"body": "text"}]:
            self.assertIn("Error", self.invoke(FETCH, {"url": self.origin, **invalid}))
        self.assertEqual(self.site.requests, [])

    def test_legacy_fields_html_and_credential_isolation(self):
        text = self.fetch("/html?language=en", prompt="ignored", fetch_mode="ignored")
        self.assertIn(self.origin + "/html?language=en", text)
        self.assertIn("# Welcome & 🌲", text)
        self.assertIn("Read this first.\nNext 日本.", text)
        for hidden in ["secret-script", "display:none", "omitted", "<b>", "<p ", "ignored"]:
            self.assertNotIn(hidden, text)
        [(method, target, headers)] = self.site.requests
        self.assertEqual((method, target), ("GET", "/html?language=en"))
        self.assertEqual(headers["user-agent"], "MiniMaxAgent")
        self.assertNotIn(KEY, str(headers))
        self.assertNotIn(HIDDEN, str(headers))
        self.assertFalse({"authorization", "cookie", "x-from-curlrc", "proxy-authorization"} & headers.keys())

    def test_web_does_not_inherit_the_model_proxy(self):
        # The model uses localhost while web_fetch targets literal IPv4.
        # An inherited proxy would receive the second request instead.
        config = Path(self.env["MINIMAX_DATA_DIR"]) / "config.yaml"
        config.write_text(self.model.config().replace("127.0.0.1", "localhost"))
        self.env.update(NO_PROXY="localhost", http_proxy=self.model.origin)
        self.assertIn("fixture page", self.fetch("/plain"))
        self.assertEqual([r[1] for r in self.site.requests], ["/plain"])

    def test_head_and_content_types(self):
        text = self.fetch("/binary", method="HEAD")
        self.assertIn("HTTP 200", text)
        self.assertIn("application/octet-stream", text)
        self.assertEqual(self.site.requests[0][0], "HEAD")
        self.assertIn('{"value":3}', self.fetch("/json"))
        self.assertIn("fixture page", self.fetch("/hints"))
        for path in ["/binary", "/invalid", "/nul", "/unknown"]:
            self.assertIn("Error", self.fetch(path))
        self.assertIn("HTTP 404", self.fetch("/missing"))

    def test_redirects_never_reach_another_path_or_origin(self):
        self.assertIn("HTTP 302", self.fetch("/redirect"))
        self.site.redirect = self.model.origin
        self.assertIn("HTTP 302", self.fetch("/elsewhere"))
        self.env["MCODE_SEARCH_URL"] = self.origin + "/search-redirect"
        self.assertIn("HTTP 302", self.invoke(SEARCH, {"query": "blocked"}))
        self.assertEqual([urlsplit(r[1]).path for r in self.site.requests],
                         ["/redirect", "/elsewhere", "/search-redirect"])

    def test_body_limit_and_utf8_truncation(self):
        self.site.pages["/large"] = ("text/plain", ("first" + "語🌲" * 25000 + "last").encode())
        text = self.fetch("/large")
        self.assertIn("first", text)
        self.assertTrue(text.endswith("last"))
        self.assertIn("[web_fetch response truncated:", text)
        self.assertLessEqual(len(text.encode()), 65536)
        self.assertNotIn("�", text)
        for path in ["/huge", "/chunked"]:
            self.site.pages[path] = ("text/plain", b"x" * (2 * 1024 * 1024 + 1))
            self.assertIn("2 MiB", self.fetch(path))

    def test_search_encodes_once_and_only_returns_evidence(self):
        self.env["MCODE_SEARCH_URL"] = self.endpoint
        query = 'site:docs.test C++ & a=b? #🌲 "item"'
        result = self.invoke(SEARCH, {"query": query, "freshness": "day", "search_type": "news", "count": 1},
                             permission="off")
        self.assertEqual(json.loads(result), {"code": 0, "total": 1, "results": [
            {"link": "https://docs.test/first", "title": "First hit", "snippet": "A & B 🌲"}]})
        [(method, url, headers)] = self.site.requests
        target = urlsplit(url)
        self.assertEqual((method, target.path), ("GET", "/service/search"))
        self.assertEqual(parse_qs(target.query), {"format": ["json"], "q": [query],
                                                "categories": ["news"], "time_range": ["day"]})
        self.assertNotIn("authorization", headers)
        self.assertNotIn(self.endpoint, json.dumps(self.requests))

    def test_search_default_count_no_result_and_error_payloads(self):
        self.env["MCODE_SEARCH_URL"] = self.endpoint
        self.site.payload["results"] = [{"url": f"https://docs.test/{n}"} for n in range(15)]
        result = json.loads(self.invoke(SEARCH, {"query": "example"}))
        self.assertEqual(len(result["results"]), 10)
        self.assertEqual(parse_qs(urlsplit(self.site.requests[-1][1]).query),
                         {"format": ["json"], "q": ["example"]})
        self.site.payload = {"results": []}
        self.assertEqual(json.loads(self.invoke(SEARCH, {"query": "example"}))["results"], [])
        for bad in [{"error": HIDDEN}, {"code": 400, "results": []}, {"results": "bad"}, None]:
            self.site.payload = bad
            self.assertIn("Error", self.invoke(SEARCH, {"query": "example"}))
        self.env["MCODE_SEARCH_URL"] = self.origin + "/html"
        self.assertIn("Error", self.invoke(SEARCH, {"query": "example"}))

    def test_search_rejects_bad_filters_before_network(self):
        self.env["MCODE_SEARCH_URL"] = self.endpoint
        for invalid in [
            {"count": 0}, {"count": "1"}, {"count": 1.5}, {"count": 21}, {"query": " "},
            {"query": "test\nline"}, {"query": "a" * 2049}, {"search_type": "images"},
            {"freshness": "today"}, {"url": self.origin + "/private"}, {"endpoint": "other"},
        ]:
            self.assertIn("Error", self.invoke(SEARCH, {"query": "test", **invalid}))
        self.assertEqual(self.site.requests, [])

    def test_remaining_turn_deadline_closes_stalled_connection(self):
        self.env["MCODE_WEB_ORIGINS"] = self.origin
        self.invoke(FETCH, {"url": self.origin + "/slow"}, timeout="1s", code=6)
        self.assertTrue(self.site.waiting.is_set())
        self.assertTrue(self.site.disconnected.wait(2))

    def test_ctrl_c_cancels_stalled_curl_then_restores_terminal(self):
        # The terminal signal watcher runs in a second Blood worker.
        self.env["BLOOD_THREADS"] = "2"
        self.env["MCODE_WEB_ORIGINS"] = self.origin
        self.script(FETCH, {"url": self.origin + "/slow"})
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        child = subprocess.Popen([BINARY, "--permission", "full"], cwd=self.work, env=self.env,
                                 stdin=slave, stdout=slave, stderr=slave)

        def until_prompt():
            output = bytearray()
            end = time.monotonic() + 5
            while b"\x1b[?2004h" not in output:
                if child.poll() is not None or time.monotonic() >= end:
                    self.fail(f"Terminal did not return to prompt: {output[-400:]!r}")
                if select.select([master], [], [], .1)[0]:
                    output.extend(os.read(master, 65536))
            return output

        try:
            until_prompt()
            os.write(master, b"check this page\r")
            self.assertTrue(self.site.waiting.wait(3))
            child.send_signal(signal.SIGINT)
            self.assertTrue(self.site.disconnected.wait(2))
            self.assertIn(b"Turn cancelled.", until_prompt())
            os.write(master, b"\x04")
            self.assertEqual(child.wait(timeout=5), 0)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


if __name__ == "__main__":
    unittest.main()
