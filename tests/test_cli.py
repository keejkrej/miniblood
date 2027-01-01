"""Black-box CLI tests with isolated profiles, real sessions and a loopback model."""

import argparse
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

if __package__:
    from .test_providers import CHAT, KEY, Fixture, chat
    from .test_sandbox import available as sandbox_available
else:
    from test_providers import CHAT, KEY, Fixture, chat
    from test_sandbox import available as sandbox_available


BIN = Path(__file__).resolve().parents[1] / "mcode"


class DelayedFixture(Fixture):
    def respond(self, request):
        if self.server.block_at == len(self.server.requests):
            self.server.waiting.set()
            self.server.release.wait(15)
            return
        super().respond(request)


def tool_call(name, args):
    call = {"id": "test-call", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}
    return {"choices": [{"message": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}


def write_call(name):
    return tool_call("write", {"path": name, "content": "completed write\n"})


class Cli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mcode-cli-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.home.mkdir()
        self.work.mkdir()
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "LANG": "C.UTF-8"}
        server = self.server = ThreadingHTTPServer(("127.0.0.1", 0), DelayedFixture)
        server.requests = []
        server.script = []
        server.gate = None
        server.block_at = None
        server.waiting = threading.Event()
        server.release = threading.Event()
        worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.release.set)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "defaultModel": "custom_provider:first/primary",
            "custom_provider": {
                key: {"api": CHAT, "models": {model: {}}, "options": {
                    "baseURL": f"http://127.0.0.1:{server.server_port}/{key}/v1", "apiKey": KEY,
                }}
                for key, model in [("first", "primary"), ("second", "alternate")]
            },
        }))

    def command(self, *args):
        return [str(BIN), "--config", str(self.config), *args]

    def invoke(self, *args, stdin="", status=0):
        proc = subprocess.run(self.command(*args), cwd=self.work, env=self.env, input=stdin,
                              capture_output=True, text=True, timeout=15)
        self.assertNotIn(KEY, proc.stderr + proc.stdout)
        self.assertEqual(proc.returncode, status, proc)
        return proc

    def execute(self, *args, status=0):
        proc = self.invoke("exec", "--output-format=json", *args, status=status)
        return json.loads(proc.stdout)

    def saved(self, session_id):
        files = list(self.home.rglob(f"{session_id}.json"))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text())

    def seed(self):
        self.server.script.append((200, chat("Initial reply")))
        return self.execute("Start the session")["sessionId"]

    def test_explicit_config_cannot_redirect_provider_mutations(self):
        original = self.config.read_bytes()
        link = self.root / "link"
        link.symlink_to(self.config)
        for action in [
            ["set-minimax-key", "--api-key", KEY],
            ["add", "--name", "extra", "--base-url", "https://fixture.invalid",
             "--api-key", KEY, "--model", "model1"],
            ["remove", "custom_provider:first", "--yes"],
            ["use", "api-key"],
        ]:
            for path in [link, self.config]:
                with self.subTest(action=action[0], path=path.name):
                    proc = subprocess.run([BIN, "provider", *action, "--config", path],
                                          cwd=self.work, env=self.env, capture_output=True, timeout=5)
                    self.assertEqual(proc.returncode, 2)
                    self.assertIn(b"cannot use --config", proc.stderr)
                    self.assertNotIn(KEY.encode(), proc.stdout + proc.stderr)
                    self.assertEqual(self.config.read_bytes(), original)
                    self.assertTrue(link.is_symlink())
        self.assertFalse(any(self.home.iterdir()))

    def test_saved_plan_blocks_writes_on_continue_and_explicit_resume(self):
        session_id = self.seed()
        self.invoke("--session", session_id, stdin="/plan on\n/exit\n")
        self.assertTrue(self.saved(session_id)["plan"])
        for resume in (("--session", session_id), ("--continue",)):
            with self.subTest(resume=resume[0]):
                self.server.script.extend([(200, write_call("blocked.txt")), (200, chat("Stopped"))])
                self.execute(*resume, "--permission", "full", "Please write")
                tools = self.server.requests[-2][2]["tools"]
                self.assertNotIn("write", [item["function"]["name"] for item in tools])
                self.assertFalse((self.work / "blocked.txt").exists())
                self.assertTrue(self.saved(session_id)["plan"])
                self.assertFalse(self.server.script)

    def test_model_override_lasts_one_attempt_even_on_failure(self):
        session_id = self.seed()
        for code, reply in [(200, chat("Alternate")), (400, {"error": {"message": "Bad request"}})]:
            with self.subTest(status=code):
                self.server.script.extend([(code, reply), (200, chat("Primary again"))])
                self.execute("--session", session_id, "--model", "custom_provider:second/alternate",
                             "Temporary selection", status=0 if code == 200 else 4)
                self.assertIn("/second/", self.server.requests[-1][0])
                self.assertEqual(self.saved(session_id)["model"], "custom_provider:first/primary")
                self.execute("--continue", "What did you do?")
                self.assertIn("/first/", self.server.requests[-1][0])
                self.assertEqual(self.server.requests[-1][2]["model"], "primary")
                self.assertFalse(self.server.script)

    def test_acp_effort_resumes_unless_overridden_or_no_longer_supported(self):
        settings = json.loads(self.config.read_text())
        primary = settings["custom_provider"]["first"]["models"]["primary"]
        primary["thinking"] = {"effortOptions": ["low", "high"]}
        self.config.write_text(json.dumps(settings))
        sid = self.seed()
        calls = [
            ("initialize", {"protocolVersion": 1, "clientCapabilities": {}}),
            ("session/resume", {"cwd": str(self.work), "sessionId": sid, "mcpServers": []}),
            ("session/set_config_option", {"sessionId": sid, "configId": "thinkingEffort", "value": "low"}),
            ("session/close", {"sessionId": sid}),
        ]
        frames = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n"
                         for i, (method, params) in enumerate(calls, 1))
        reply = self.invoke("acp", stdin=frames)
        responses = [json.loads(line) for line in reply.stdout.splitlines()]
        self.assertEqual([frame["id"] for frame in responses if "result" in frame], [1, 2, 3, 4], responses)
        self.assertEqual(self.saved(sid)["effort"], "low")

        def resume(*args):
            self.server.script.append((200, chat("Resumed")))
            self.execute(*args, "Continue")
            return self.server.requests[-1][2]

        self.assertEqual(resume("--session", sid)["reasoning_effort"], "low")
        self.assertEqual(resume("--continue", "--effort", "high")["reasoning_effort"], "high")
        alternate = resume("--session", sid, "--model", "custom_provider:second/alternate")
        self.assertEqual(alternate["model"], "alternate")
        self.assertNotIn("reasoning_effort", alternate)
        self.assertEqual(self.saved(sid)["effort"], "low")
        self.assertEqual(self.saved(sid)["model"], "custom_provider:first/primary")
        self.assertEqual(resume("--continue")["reasoning_effort"], "low")

        primary["thinking"]["effortOptions"] = ["high"]
        self.config.write_text(json.dumps(settings))
        self.assertNotIn("reasoning_effort", resume("--session", sid))
        self.invoke("exec", "--continue", "--effort", "low", "Invalid explicit effort", status=3)

    def interrupt(self, sig, *, background=False):
        self.server.block_at = 1
        if background:
            import fcntl
            # The lock must survive into sleep, and be gone by the time the CLI
            # exits. This checks process cleanup without waiting for a long job.
            reply = tool_call("bash", {
                "command": "exec 9>job.lock && flock -x 9 && printf 'completed write\\n' > changed.txt && exec sleep 20",
                "run_in_background": True,
            })
            flags = ["--permission=full", "--sandbox=workspace-write"]
        else:
            reply = write_call("changed.txt")
            flags = []
        self.server.script = [(200, reply)]
        command = self.command("exec", "--output-format=stream-json", "--timeout=30s", *flags, "Write and wait")
        with subprocess.Popen(command, cwd=self.work, env=self.env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                self.assertTrue(self.server.waiting.wait(8), "Never reached the second model request")
                marker = self.work / "changed.txt"
                if background:
                    deadline = time.monotonic() + 5
                    while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < deadline:
                        self.server.release.wait(0.01)
                    self.assertTrue(marker.exists(), "Background command never started")
                    with (self.work / "job.lock").open() as lock:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(marker.read_text(), "completed write\n")
                proc.send_signal(sig)
                output, err = proc.communicate(timeout=6)
            finally:
                self.server.release.set()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        self.assertEqual(proc.returncode, 130, (output, err))
        if background:
            with (self.work / "job.lock").open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        events = [json.loads(line) for line in output.splitlines()]
        self.assertEqual([item["type"] for item in events].count("exec.completed"), 1)
        self.assertEqual(events[-1]["type"], "exec.completed")
        self.assertEqual(events[-2]["type"], "turn.failed")
        result = events[-1]["result"]
        self.assertEqual(result["status"], "cancelled")
        session = self.saved(result["sessionId"])
        self.assertEqual(session["messages"][-1]["role"], "tool")
        self.assertEqual(session["messages"][-1]["tool_call_id"], "test-call")
        self.assertNotIn(KEY, output + err)

    def test_sigint_preserves_tool_results_and_emits_one_terminal_event(self):
        self.interrupt(signal.SIGINT)

    def test_sigint_stops_an_active_sandboxed_background_process(self):
        if not sandbox_available() or not Path("/usr/bin/flock").is_file():
            self.skipTest("Requires Linux Bubblewrap and flock")
        self.interrupt(signal.SIGINT, background=True)

    def test_sigterm_preserves_tool_results_and_emits_one_terminal_event(self):
        self.interrupt(signal.SIGTERM)

    @unittest.skipUnless(hasattr(os, "sched_setaffinity"), "Requires CPU affinity controls")
    def test_interrupt_still_finishes_when_limited_to_one_cpu(self):
        # The child inherits the calling thread's affinity. One compute worker
        # must still allow a signal watcher while the model request is blocked.
        available = os.sched_getaffinity(0)
        try:
            os.sched_setaffinity(0, {min(available)})
            self.interrupt(signal.SIGINT)
        finally:
            os.sched_setaffinity(0, available)

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=cli@example.invalid", *args],
                       cwd=self.work, env={**self.env, "GIT_CONFIG_NOSYSTEM": "1"}, check=True,
                       capture_output=True, timeout=5)

    def test_git_review_excludes_config_aliases_but_keeps_ordinary_links(self):
        self.git("init", "-q")
        replaced = self.work / "replaced.txt"
        deleted = self.work / "deleted.txt"
        replaced.write_text("Old file\n")
        deleted.write_text("Deleted line\n")
        self.git("add", "replaced.txt", "deleted.txt")
        self.git("commit", "-qm", "Initial")
        replaced.unlink()
        deleted.unlink()
        aliases = ["replaced.txt", "staged-copy.txt", "untracked-copy.txt", "hidden.txt", "assumed.txt"]
        for alias in aliases:
            os.link(self.config, self.work / alias)
        ordinary = self.work / "ordinary.txt"
        ordinary.write_text("Review this change\n")
        os.link(ordinary, self.work / "ordinary-copy.txt")
        self.git("add", "staged-copy.txt", "ordinary-copy.txt", "hidden.txt", "assumed.txt")
        self.git("update-index", "--skip-worktree", "hidden.txt")
        self.git("update-index", "--assume-unchanged", "assumed.txt")
        (self.work / "hidden.txt").unlink()
        (self.work / "assumed.txt").unlink()
        (self.work / "assumed.txt").write_text("Appears safe at the time of review\n")
        answer = ('<review-candidates version="2" verdict="pass">'
                  '<summary>Checked.</summary><findings/></review-candidates>')
        self.server.script = [(200, chat(answer))]
        self.invoke("exec", "review", "--output-format=json")
        sent = json.dumps(self.server.requests[0][2]["messages"])
        self.assertNotIn(KEY, sent)
        for alias in aliases:
            self.assertNotIn(alias, sent)
        self.assertIn("Review this change", sent)
        self.assertIn("ordinary-copy.txt", sent)
        self.assertIn("Deleted line", sent)

    def test_review_of_file_replaced_by_directory_excludes_private_children(self):
        self.git("init", "-q")
        old = self.work / "bundle"
        old.write_text("Old line one\nOld line two\n")
        self.git("add", "bundle")
        self.git("commit", "-qm", "Initial")
        old.unlink()
        old.mkdir()
        os.link(self.config, old / "apparently-public.txt")
        (old / "allowed.txt").write_text("Approved child\n")
        self.git("add", "-A")
        answer = ('<review-candidates version="2" verdict="pass">'
                  '<summary>Checked.</summary><findings/></review-candidates>')
        self.server.script = [(200, chat(answer))]
        self.invoke("exec", "review", "--output-format=json")
        sent = self.server.requests[0][2]["messages"][-1]["content"]
        self.assertNotIn(KEY, sent)
        self.assertNotIn("apparently-public.txt", sent)
        self.assertIn("-Old line two", sent)
        self.assertEqual(sent.count("+Approved child"), 1)
        context = json.loads(sent.split("<review-context>", 1)[1].split("</review-context>", 1)[0])
        files = {f["path"]: f for f in context["changedFiles"]}
        self.assertEqual(set(files), {"bundle", "bundle/allowed.txt"})
        self.assertEqual(files["bundle"]["status"], "deleted")
        self.assertEqual(files["bundle"]["ranges"], [
            {"side": "old", "kind": "deleted", "startLine": 1, "endLine": 2},
        ])

    def test_review_stream_only_publishes_grounded_findings(self):
        self.git("init", "-q")
        (self.work / "demo.txt").write_text("Before\n")
        (self.work / "related.txt").write_text("Unchanged\n")
        self.git("add", "demo.txt", "related.txt")
        self.git("commit", "-qm", "Initial")
        (self.work / "demo.txt").write_text("After\n")
        expected = '<target type="line-range" path="demo.txt" side="new" start-line="1" end-line="1"/>'
        other = expected.replace("demo.txt", "related.txt")
        anchor = '<related-change path="demo.txt" side="old" start-line="1" end-line="1"/>'
        cases = [(expected, True), (other + anchor, True), (other, False),
                 (expected.replace('end-line="1"', 'end-line="99"'), False),
                 ('<target type="file" path="demo.txt" state="deleted"/>', False)]
        for target, valid in cases:
            with self.subTest(target=target):
                xml = ('<review-candidates version="2" verdict="needs-changes">'
                       '<summary>Summary</summary><findings><finding priority="P2">'
                       f'{target}<title>Grounding marker</title><content>Change.</content>'
                       '</finding></findings></review-candidates>')
                self.server.script.append((200, chat(xml)))
                proc = self.invoke("exec", "review", "--output-format=stream-json", status=0 if valid else 4)
                self.assertNotIn("<review-candidates", proc.stdout)
                self.assertNotIn("<related-change", proc.stdout)
                self.assertEqual("Grounding marker" in proc.stdout, valid)
                events = [json.loads(line) for line in proc.stdout.splitlines()]
                self.assertEqual(events[-1]["type"], "exec.completed")
                result = events[-1]["result"]
                if valid:
                    self.assertEqual(result["output"]["verdict"], "needs_changes")
                    self.assertEqual(result["output"]["findings"][0]["title"], "Grounding marker")
                else:
                    self.assertEqual(result["error"]["code"], "REVIEW_RESULT_INVALID")
                    self.assertNotIn("output", result)

    def stalled_stream(self, *, interrupt, merged=False):
        # Wait for the real pipe to lose writability, without reading a single
        # event. A sleeping consumer is distinct from a disconnected one (EPIPE).
        session_id = self.seed()
        self.server.script = [
            (200, write_call("changed.txt")),
            (200, chat("large output " * 24000)),
        ]
        timeout = "30s" if interrupt else "2s"
        command = self.command("exec", "--session", session_id, "--output-format=stream-json",
                               "--timeout", timeout, "Write then produce a long reply")
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        # Exercise both inherited modes. Duplicates share file status flags.
        blocking = merged or interrupt
        os.set_blocking(writer, blocking)
        with subprocess.Popen(command, cwd=self.work, env=self.env, stdin=subprocess.DEVNULL,
                              stdout=writer, stderr=subprocess.STDOUT if merged else subprocess.PIPE) as proc:
            try:
                limit = time.monotonic() + 5
                while (proc.poll() is None and time.monotonic() < limit and
                       select.select([], [writer], [], 0)[1]):
                    self.server.release.wait(0.01)
                self.assertIsNone(proc.poll(), "Exited before blocking on the event stream")
                self.assertFalse(select.select([], [writer], [], 0)[1], "Pipe never filled")
                self.assertEqual(len(self.server.requests), 3)
                self.assertEqual((self.work / "changed.txt").read_text(), "completed write\n")
                if interrupt:
                    proc.send_signal(signal.SIGINT)
                proc.wait(timeout=5 if interrupt else 7)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            self.assertEqual(proc.returncode, 130 if interrupt else 6, None if merged else proc.stderr.read())
            self.assertEqual(os.get_blocking(writer), blocking)
        tools = [msg for msg in self.saved(session_id)["messages"] if msg["role"] == "tool"]
        self.assertEqual([msg["tool_call_id"] for msg in tools], ["test-call"])

    def test_sigint_with_stalled_event_pipe_preserves_completed_write(self):
        self.stalled_stream(interrupt=True)

    def test_timeout_with_stalled_event_pipe_preserves_completed_write(self):
        self.stalled_stream(interrupt=False)

    def test_merged_stalled_pipe_does_not_block_cancellation_diagnostics(self):
        self.stalled_stream(interrupt=True, merged=True)

    def test_merged_stalled_pipe_does_not_block_timeout_diagnostics(self):
        self.stalled_stream(interrupt=False, merged=True)

    def test_closed_event_pipe_stops_before_contacting_the_provider(self):
        reader, writer = os.pipe()
        os.close(reader)
        try:
            proc = subprocess.run(self.command("exec", "--output-format=stream-json", "Hello"),
                                  cwd=self.work, env=self.env, stdout=writer, stderr=subprocess.PIPE,
                                  stdin=subprocess.DEVNULL, timeout=5)
        finally:
            os.close(writer)
        self.assertEqual(proc.returncode, 141, proc.stderr)
        self.assertEqual(self.server.requests, [])

    def test_attachments_and_diagnostics_do_not_repeat_content_in_logs(self):
        (self.work / "notes.txt").write_text("DEFERRED_TEXT")
        (self.work / "sample.png").write_bytes(b"abc")
        self.server.script.append((200, chat("PRIVATE_REPLY")))
        result = self.execute("--file", "notes.txt", "--file", "sample.png",
                              "--diagnostics-dir", "diag", "PRIVATE_PROMPT")
        self.assertEqual(result["output"], "PRIVATE_REPLY")
        parts = self.server.requests[0][2]["messages"][-1]["content"]
        self.assertIn("PRIVATE_PROMPT", parts[0]["text"])
        self.assertIn("notes.txt", parts[0]["text"])
        self.assertNotIn("DEFERRED_TEXT", parts[0]["text"])
        self.assertEqual(parts[1]["image_url"]["url"], "data:image/png;base64,YWJj")
        directory = self.work / "diag"
        status = json.loads((directory / "diagnostics-status.json").read_text())
        self.assertTrue(status["diagnosticsComplete"])
        for path in directory.iterdir():
            self.assertFalse(path.stat().st_mode & 0o077)
            for marker in (KEY, "PRIVATE_PROMPT", "PRIVATE_REPLY", "DEFERRED_TEXT", "base64,YWJj"):
                self.assertNotIn(marker, path.read_text())

    def test_structured_last_message_preserves_provider_serialization(self):
        raw = ' { "answer": 42 } \n'
        self.server.script.append((200, chat(raw)))
        result = self.execute("--output-schema", '{"type":"object"}', "-o", "result.json", "Answer")
        self.assertEqual(result["output"], {"answer": 42})
        self.assertEqual((self.work / "result.json").read_text(), raw)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--bin", type=Path)
    known, unknown = parser.parse_known_args()
    if known.bin:
        BIN = known.bin.resolve()
    unittest.main(argv=[sys.argv[0], *unknown])
