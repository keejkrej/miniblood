"""Public CLI checks using a real terminal and the loopback workflow model.

Run with Python 3 on POSIX after building mcode. MCODE_BIN overrides ./mcode.
"""

import base64
import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
from workflows.model import KEY, Model


BIN = Path(os.environ.get("MCODE_BIN", Path(__file__).resolve().parents[1] / "mcode")).resolve()
PROMPT = b"\x1b[?2004h"
ALT_ON = b"\x1b[?1049h"
ALT_OFF = b"\x1b[?1049l"


class Terminal(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mcode-terminal-")
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.workspace = home / "repo"
        self.data = home / "profile"
        self.workspace.mkdir(mode=0o700)
        self.data.mkdir(mode=0o700)
        self.env = {
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "TERM": "xterm-256color",
            "NO_COLOR": "1",
            "HOME": str(home),
            "MINIMAX_DATA_DIR": str(self.data),
        }

    def start(self, *args):
        self.master, self.slave = pty.openpty()
        self.addCleanup(os.close, self.master)
        self.addCleanup(os.close, self.slave)
        self.original = termios.tcgetattr(self.slave)
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 96, 0, 0))
        self.proc = subprocess.Popen(
            [BIN, *args],
            cwd=self.workspace,
            env=self.env,
            stdin=self.slave,
            stdout=self.slave,
            stderr=self.slave,
        )
        self.addCleanup(self.cleanup_child)
        return self.read_until(PROMPT)

    def cleanup_child(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()

    def read_until(self, marker):
        chunks = bytearray()
        deadline = time.monotonic() + 10
        while marker not in chunks:
            remain = deadline - time.monotonic()
            if remain <= 0 or self.proc.poll() is not None:
                self.fail(f"waiting for {marker!r}, exit {self.proc.poll()}, output {bytes(chunks[-800:])!r}")
            if select.select([self.master], [], [], min(remain, 0.1))[0]:
                chunks.extend(os.read(self.master, 65536))
        return bytes(chunks)

    def send(self, raw):
        if isinstance(raw, str):
            raw = raw.encode()
        os.write(self.master, raw)

    def submit(self, line):
        self.send(line + "\r")
        return self.read_until(PROMPT)

    def finish(self, keys=b"\x04"):
        self.send(keys)
        self.assertEqual(self.proc.wait(timeout=10), 0)
        self.assertEqual(termios.tcgetattr(self.slave), self.original)
        output = bytearray()
        while select.select([self.master], [], [], 0)[0]:
            output.extend(os.read(self.master, 65536))
        self.assertIn(b"\x1b[?2004l", output)
        return output

    @staticmethod
    def ignore_disconnects(server):
        report = server.handle_error

        def handle_error(request, address):
            if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
                report(request, address)

        server.handle_error = handle_error

    def model(self, script):
        server = Model()
        self.addCleanup(server.close)
        server.script = script
        self.env.update(ALL_PROXY=server.origin, NO_PROXY="127.0.0.1")
        config = self.data / "config.yaml"
        config.write_text(server.config(), encoding="utf-8")
        config.chmod(0o600)
        return server

    def snapshots(self):
        root = self.data / "miniblood" / "sessions"
        return [json.loads(path.read_text(encoding="utf-8")) for path in root.glob("*/*.json")]

    def test_fullscreen_keyboard_and_restore_without_credentials(self):
        start = self.start("--tui-mode=fullscreen")
        self.assertIn(ALT_ON, start)
        self.assertIn(b"MiniMax Code", start)
        self.assertNotIn(b"\x1b[1;", start)
        self.assertIn(b"Workspace", self.submit("/sta\t"))
        self.assertIn(b"Workspace", self.submit("\x1b[A"))
        self.assertIn(b"Plan mode on", self.submit("/plan"))
        self.send(b"\x1b[Z")
        self.assertIn(b"Plan mode off", self.read_until(PROMPT))
        self.assertIn(b"/sessions", self.submit("/help"))
        self.assertIn(ALT_OFF, self.finish())

    def test_offline_actions_and_explicit_clipboard_transfer(self):
        message = "# Result\nHello 👋\x1b[2J"
        model = self.model(lambda request: message)
        self.start()
        self.assertIn(b"Ctrl+J", self.submit("/hotkeys"))
        self.assertIn(b"Theme  color", self.submit("/theme color"))
        self.assertIn(b"Theme  plain", self.submit("/theme plain"))
        self.assertIn(b"No local Plugins installed", self.submit("/plugins"))
        self.assertIn(b"MCP servers configured", self.submit("/mcp"))
        self.assertIn(b"No assistant reply", self.submit("/copy"))
        reply = self.submit("reply in Markdown")
        self.assertNotIn(b"\x1b]52", reply)
        self.assertNotIn(b"\x1b[2J", reply)
        result = self.submit("/copy")
        payload = re.search(rb"\x1b]52;c;([A-Za-z0-9+/=]+)\x07", result)
        self.assertIsNotNone(payload)
        self.assertEqual(base64.b64decode(payload.group(1)).decode(), message.replace("\x1b", ""))
        self.assertEqual(model.calls, 1)
        self.assertIsNone(model.error)
        self.finish()

    def test_doctor_checks_local_configuration_without_a_request(self):
        model = self.model(lambda request: "unexpected")
        self.start()
        config = self.data / "config.yaml"
        # A normal profile load may tighten permissions. Inspection must not.
        config.chmod(0o640)
        original = config.read_bytes()
        help_text = self.submit("/help")
        self.assertIn(b"/doctor", help_text)
        self.assertIn(b"/config", help_text)
        report = self.submit("/doc\t")
        self.assertIn(b"Configuration check", report)
        self.assertIn(b"VALID", report)
        details = self.submit("/config")
        self.assertIn(b"Effective configuration", details)
        self.assertIn(b"openai-completions", details)
        self.assertIn(b"Custom providers  1", details)
        for output in (report, details):
            self.assertIn(os.fsencode(config), output)
            self.assertIn(b"custom_provider:workflow/workflow-model", output)
            self.assertNotIn(KEY.encode(), output)
            self.assertNotIn(model.origin.encode(), output)
        self.submit("/btw")
        self.assertIn(b"VALID", self.submit("/doctor"))
        self.assertIn(b"Use /parent", self.submit("/config"))
        self.assertEqual(config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(model.calls, 0)
        self.assertIsNone(model.error)
        self.assertEqual(self.snapshots(), [])
        self.finish()

    def test_doctor_rechecks_missing_malformed_and_unsafe_profiles(self):
        self.start()
        config = self.data / "config.yaml"
        report = self.submit("/doctor")
        self.assertIn(b"Missing", report)
        self.assertIn(b"API_KEY_MISSING", report)
        self.assertFalse(config.exists())
        config.write_text("defaultModel: [secret\n", encoding="utf-8")
        config.chmod(0o600)
        report = self.submit("/doctor")
        self.assertIn(b"CONFIG_PARSE_FAILED", report)
        self.assertIn(b"Next step", report)
        self.assertNotIn(b"secret", report)
        config.write_text("minimax_api:\n  apiKey: secret\n  baseURL: https://secret@example.org\n")
        for cmd in ("/doctor", "/config"):
            report = self.submit(cmd)
            self.assertIn(b"ISSUES", report)
            self.assertNotIn(b"secret", report)
        config.chmod(0o666)
        self.assertIn(b"CONFIG_READ_FAILED", self.submit("/doctor"))
        self.assertEqual(config.stat().st_mode & 0o777, 0o666)
        self.assertEqual(self.snapshots(), [])
        self.finish()

    def test_config_uses_explicit_path_and_filters_terminal_controls(self):
        config = self.workspace / "local.json"
        config.write_text(json.dumps({
            "baseURL": "http://127.0.0.1/private-endpoint",
            "headers": {"X-Private": "private-header"},
            "model": "alpha\x1b[2J\nInjected",
        }))
        self.start("--config", config.name)
        for cmd in ("/doctor", "/config"):
            output = self.submit(cmd)
            self.assertIn(os.fsencode(config), output)
            self.assertIn(b"configured/alpha", output)
            self.assertNotIn(b"\x1b[2J", output)
            self.assertNotIn(b"\nInjected", output)
            self.assertNotIn(b"private-", output)
        config.rename(self.workspace / "moved")
        config.symlink_to("moved")
        self.assertIn(b"CONFIG_READ_FAILED", self.submit("/doctor"))
        self.finish()

    def test_paste_is_data_and_shell_requires_direct_authorization(self):
        self.assertNotIn(ALT_ON, self.start())
        sentinel = self.workspace / "pasted"
        self.send(b"\x1b[200~!touch pasted\r\n/quit\x1b[201~")
        self.read_until(b"/quit")
        self.assertFalse(sentinel.exists())
        self.send(b"\x03")
        self.read_until(PROMPT)
        self.assertIn(b"require", self.submit("!touch pasted"))
        self.assertIn(b"full", self.submit("/permission full"))
        self.submit("/plan on")
        self.assertIn(b"require", self.submit("!touch pasted"))
        self.submit("/plan off")
        self.assertFalse(sentinel.exists())
        self.submit("!!printf hidden > private")
        self.assertEqual((self.workspace / "private").read_text(), "hidden")
        self.assertEqual(self.snapshots(), [])
        self.submit("!printf hello > visible")
        self.assertEqual((self.workspace / "visible").read_text(), "hello")
        saved = self.snapshots()
        self.assertEqual(len(saved), 1)
        self.assertIn("visible", saved[0]["messages"][0]["content"])
        self.assertNotIn("hidden", str(saved))
        self.assertNotIn(ALT_OFF, self.finish(b"/quit\r"))

    def test_turn_history_fork_rewind_side_and_export(self):
        seen = []

        def script(request):
            prompts = [m["content"] for m in request["messages"] if m["role"] == "user"]
            seen.append(prompts)
            return "answer-" + prompts[-1] + "\x1b[2J"

        model = self.model(script)
        self.start()
        response = self.submit("keep 👋🏿\x7fme")
        self.assertIn(b"answer-keep me", response)
        self.assertNotIn(b"\x1b[2J", response)
        self.submit("/rename Root chat")
        self.submit("/btw side")
        self.assertIn(b"main conversation", self.submit("/parent"))
        self.submit("next")
        self.assertEqual(seen, [["keep me"], ["keep me", "side"], ["keep me", "next"]])
        self.assertEqual(len(self.snapshots()), 1)
        self.assertIn(b"10 total", self.submit("/usage"))
        self.assertIn(b"Forked", self.submit("/fork Variant"))
        self.submit("/rewind")
        self.submit("alternate")
        self.assertEqual(seen[-1], ["keep me", "alternate"])
        self.assertIn(b"Root chat", self.submit("/parent"))
        self.assertIn(b"Root chat", self.submit("/sessions Root"))
        self.assertIn(b"Root chat", self.submit("/resume 1"))
        self.assertIn(b"Saved", self.submit("/export log.md"))
        log = (self.workspace / "log.md").read_text(encoding="utf-8")
        self.assertIn("answer-next", log)
        self.assertNotIn("answer-side", log)
        self.assertNotIn("alternate", log)
        self.assertIn(b"already exists", self.submit("/export log.md"))
        self.assertEqual(len(self.snapshots()), 2)
        self.assertNotIn(KEY, str(self.snapshots()))
        self.assertIsNone(model.error)
        self.finish()

    def test_goals_never_restart_without_consent(self):
        requests = []
        replies = [
            "Checked the build.\n[GOAL_CONTINUE]",
            "Checked the tests.\n[GOAL_CONTINUE]",
            "Done.\n[GOAL_COMPLETE]",
            "Progress.\n[GOAL_CONTINUE]",
            "Progress.\n[GOAL_CONTINUE]",
        ]

        def script(request):
            requests.append(request)
            return replies[len(requests) - 1]

        model = self.model(script)
        self.start()
        self.assertIn(b"valid budget", self.submit("/goal build budget=-1"))
        self.assertIn(b"threshold reached", self.submit("/goal build budget=10"))
        self.assertEqual(len(requests), 2)
        record, = self.snapshots()
        self.assertEqual(record["goal"]["usedTokens"], 10)
        self.assertEqual(record["goal"]["status"], "paused")
        self.assertNotIn("GOAL_CONTINUE", str(record))
        self.assertIn(b"threshold reached", self.submit("/goal resume"))
        self.assertIn(b"paused", self.submit("/goal budget=clear"))
        self.finish()
        self.start("--continue")
        self.assertIn(b"Goal paused", self.submit("/goal"))
        self.assertEqual(len(requests), 2)
        self.assertIn(b"Goal complete", self.submit("/goal resume"))
        self.assertIn(b"progress repeated", self.submit("/goal check tests"))
        self.assertEqual(len(requests), 5)
        self.assertIn(b"Goal cleared", self.submit("/goal clear"))
        self.assertNotIn("goal", self.snapshots()[0])
        self.assertIsNone(model.error)
        self.finish()

    def test_goal_continuation_is_bounded_even_without_token_threshold(self):
        replies = []

        def script(request):
            replies.append(request)
            return f"Progress {len(replies)}.\n[GOAL_CONTINUE]"

        model = self.model(script)
        self.start()
        self.assertIn(b"Goal paused", self.submit("/goal keep going"))
        self.assertEqual(model.calls, 3)
        self.assertIn(b"Goal paused", self.submit("/goal pause"))
        self.assertEqual(model.calls, 3)
        self.assertIsNone(model.error)
        self.finish()

    def test_tool_progress_is_compact_and_redacts_contents_and_shell_arguments(self):
        (self.workspace / "README.md").write_text("private-input")
        calls = [
            ("read", {"path": "README.md"}),
            ("write", {"file_path": "output.txt", "content": "private-output"}),
            ("bash", {"command": "printf private-command > shell-result"}),
        ]

        def script(request):
            index = sum(msg["role"] == "tool" for msg in request["messages"])
            if index >= len(calls):
                return "Finished"
            name, args = calls[index]
            return {
                "id": f"tool-{index}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }

        model = self.model(script)
        self.start("--permission=full")
        screen = self.submit("exercise tools").decode()
        self.assertIn("→ read  README.md", screen)
        self.assertIn("→ write  output.txt", screen)
        self.assertIn("→ bash", screen)
        for hidden in ["private-input", "private-output", "private-command", "file_path", "command", KEY, '{', '}']:
            self.assertNotIn(hidden, screen)
        self.assertEqual((self.workspace / "output.txt").read_text(), "private-output")
        self.assertEqual((self.workspace / "shell-result").read_text(), "private-command")
        self.assertIsNone(model.error)
        self.finish()

    def test_local_command_invalidates_stale_retry_without_losing_context(self):
        requests = []

        def script(request):
            requests.append(request)
            return "" if len(requests) == 1 else "OK"

        model = self.model(script)
        self.start("--permission=full")
        self.submit("failed prompt")
        self.submit("!pwd")
        self.assertIn(b"No failed request", self.submit("/retry"))
        self.assertEqual(len(requests), 1)
        self.submit("next prompt")
        turns = [msg["content"] for msg in requests[-1]["messages"] if msg["role"] == "user"]
        self.assertEqual(turns.count("failed prompt"), 1)
        self.assertIn("pwd", turns[1])
        self.assertEqual(turns[-1], "next prompt")
        self.assertIsNone(model.error)
        self.finish()

    def test_interrupted_local_command_also_stops_running_jobs(self):
        from test_sandbox import available
        if not available():
            self.skipTest("Requires a working Bubblewrap installation")
        ids = []

        def script(request):
            msg = request["messages"][-1]
            if msg["role"] == "tool":
                ids.append(re.search(r'task_id="([^"]+)"', msg["content"]).group(1))
                return "Queued"
            return {
                "id": f"worker-{len(ids)}", "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({
                    "command": "sleep 15", "run_in_background": True, "timeout_ms": 20000,
                })},
            }

        model = self.model(script)
        self.start("--permission=full", "--sandbox=workspace-write")
        for prefix in ("!", "!!"):
            self.assertIn(b"Queued", self.submit("long job"))
            job = ids[-1]
            marker = self.workspace / "local-started"
            self.send(prefix + "touch local-started; sleep 15\r")
            deadline = time.monotonic() + 4
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(marker.exists())
            marker.unlink()
            self.proc.send_signal(signal.SIGINT)
            self.assertIn(b"cancelled", self.read_until(PROMPT))
            deadline = time.monotonic() + 4
            while b"[bash/canceled]" not in self.submit("/jobs " + job):
                if time.monotonic() >= deadline:
                    self.fail("Background job outlived interrupted local command")
                time.sleep(0.05)
        self.assertIsNone(model.error)
        self.finish()

    def test_sandbox_jobs_require_approval_and_stop_at_session_boundaries(self):
        from test_sandbox import available
        if not available():
            self.skipTest("Requires a working Bubblewrap installation")
        ids = []
        blocked = threading.Event()
        resume = threading.Event()

        def script(request):
            msg = request["messages"][-1]
            if msg["content"] == "interrupt":
                blocked.set()
                resume.wait(5)
                return "Discarded"
            if msg["role"] == "tool":
                match = re.search(r'task_id="([^"]+)"', msg["content"])
                if match:
                    ids.append(match.group(1))
                    return "Queued"
                return "Declined"
            command = (
                "printf job-result" if msg["content"] == "complete"
                else "touch started; while [ ! -e release ]; do sleep 0.1; done; touch completed"
            )
            return {
                "id": "job-" + msg["content"], "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({
                    "command": command,
                    "description": "Workspace job", "run_in_background": True, "timeout_ms": 15000,
                })},
            }

        model = self.model(script)
        self.ignore_disconnects(model)
        self.addCleanup(resume.set)
        self.start("--sandbox=workspace-write")
        self.send("denied\r")
        self.read_until(b"Approve once")
        self.send("n\r")
        self.assertIn(b"Declined", self.read_until(PROMPT))
        self.assertFalse((self.workspace / "started").exists())
        self.assertIn(b"No local background", self.submit("/jobs"))
        for step in ("stop", "permission", "idle", "active", "switch"):
            self.send(step + "\r")
            self.read_until(b"Approve once")
            self.send("y\r")
            self.assertIn(b"Queued", self.read_until(PROMPT))
            job = ids[-1]
            started = self.workspace / "started"
            deadline = time.monotonic() + 4
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(started.exists())
            started.unlink()
            self.assertIn(job.encode(), self.submit("/jobs"))
            if step == "switch":
                self.submit("/new")
                self.assertNotIn(job.encode(), self.submit("/jobs"))
                self.submit("/continue")
            elif step == "idle":
                self.send(b"\x03")
                self.read_until(PROMPT)
            elif step == "active":
                self.send("interrupt\r")
                self.assertTrue(blocked.wait(2))
                self.proc.send_signal(signal.SIGINT)
                self.assertIn(b"Turn cancelled.", self.read_until(PROMPT))
                resume.set()
            elif step == "permission":
                self.submit("/permission read")
                self.submit("/permission smart")
            else:
                self.assertIn(job.encode(), self.submit("/stop " + job))
            deadline = time.monotonic() + 4
            while b"[bash/canceled]" not in self.submit("/jobs " + job):
                if time.monotonic() >= deadline:
                    self.fail("Background job did not stop")
                time.sleep(0.05)
        (self.workspace / "release").touch()
        self.send("complete\r")
        self.read_until(b"Approve once")
        self.send("y\r")
        self.assertIn(b"Queued", self.read_until(PROMPT))
        deadline = time.monotonic() + 4
        while b"[bash/succeeded]" not in self.submit("/jobs " + ids[-1]):
            if time.monotonic() >= deadline:
                self.fail("Background job did not finish")
            time.sleep(0.05)
        self.assertIn(b"job-result", self.submit("/output " + ids[-1]))
        self.assertIn(b"job-result", self.submit("/output " + ids[-1]))
        self.assertFalse((self.workspace / "completed").exists())
        self.assertIsNone(model.error)
        self.finish()

    def test_interrupt_local_command_keeps_editor_and_history_private(self):
        self.start("--permission=full", "--tui-mode=fullscreen")
        marker = self.workspace / "started"
        self.send("!!touch started && sleep 8\r")
        deadline = time.monotonic() + 3
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(marker.exists())
        self.proc.send_signal(signal.SIGINT)
        self.assertIn(b"cancelled", self.read_until(PROMPT))
        self.assertIn(b"Workspace", self.submit("/status"))
        self.assertEqual(self.snapshots(), [])
        self.assertIn(ALT_OFF, self.finish())

    def test_interrupt_outstanding_approval_never_executes(self):
        def script(request):
            return {
                "id": "request", "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({"command": "touch forbidden"})},
            }

        model = self.model(script)
        self.start("--tui-mode=fullscreen")
        self.send("ask for an operation\r")
        self.read_until(b"Approve once")
        self.proc.send_signal(signal.SIGINT)
        self.assertIn(b"Turn cancelled.", self.read_until(PROMPT))
        self.assertFalse((self.workspace / "forbidden").exists())
        self.assertIsNone(model.error)
        self.assertIn(ALT_OFF, self.finish())

    def test_interrupt_running_turn_then_reuse_the_same_terminal(self):
        # Blocking waits lend a carrier even under a one-CPU budget.
        self.env["BLOOD_THREADS"] = "1"
        started = threading.Event()
        release = threading.Event()

        def script(request):
            if request["messages"][-1]["content"] == "wait":
                started.set()
                release.wait(5)
                return "discarded"
            return "next answer"

        model = self.model(script)
        # Cancellation deliberately closes the loopback HTTP request early.
        self.ignore_disconnects(model)
        self.addCleanup(release.set)
        self.start("--tui-mode=fullscreen")
        for _ in range(2):
            release.clear()
            started.clear()
            self.send("wait\r")
            self.assertTrue(started.wait(2))
            self.proc.send_signal(signal.SIGINT)
            self.assertIn(b"Turn cancelled.", self.read_until(PROMPT))
            release.set()
            self.assertIn(b"Workspace", self.submit("/status"))
            self.assertIn(b"next answer", self.submit("another"))
        self.assertNotIn("discarded", str(self.snapshots()))
        self.assertIsNone(model.error)
        self.assertIn(ALT_OFF, self.finish())

    def test_side_toggle_preserves_independent_drafts_and_history(self):
        requests = []

        def script(request):
            prompts = [m["content"] for m in request["messages"] if m["role"] == "user"]
            requests.append(prompts)
            return "Reply " + prompts[-1]

        model = self.model(script)
        self.start("--permission=full")
        self.submit("base")
        self.send(b"main draft\x1f")
        self.assertIn(b"read-only side", self.read_until(PROMPT))
        self.assertIn(b"Permission  read", self.submit("/status"))
        self.submit("first side")
        self.send(b"side draft\x1f")
        self.assertIn(b"main conversation", self.read_until(PROMPT))
        self.submit("")
        self.send(b"\x1f")
        self.read_until(PROMPT)
        self.submit("")
        self.assertEqual(requests, [
            ["base"], ["base", "first side"], ["base", "main draft"],
            ["base", "first side", "side draft"],
        ])
        self.send(b"\x03")
        self.assertIn(b"Closed the side", self.read_until(PROMPT))
        self.assertIn(b"Permission  full", self.submit("/status"))
        self.assertNotIn("side draft", str(self.snapshots()))
        self.submit("two\nlines")
        self.assertEqual(requests[-1][-1], "two\nlines")
        self.assertIsNone(model.error)
        self.finish()

    def test_bunny_context_is_separate_and_reset_reuses_the_session(self):
        requests = []

        def script(request):
            prompts = [m["content"] for m in request["messages"] if m["role"] == "user"]
            requests.append(prompts)
            return "OK"

        model = self.model(script)
        self.start()
        self.submit("ordinary")
        normal, = self.snapshots()
        self.finish()
        self.assertIn(b"Bunny", self.start("--bunny"))
        self.assertIn(b"Current space", self.submit("/space"))
        self.assertIn(b"/new-bunny", self.submit("/new"))
        self.submit("only bunny")
        first, = [s for s in self.snapshots() if s["id"] != normal["id"]]
        self.finish()
        self.env["MCODE_TUI_DEFAULT_AGENT"] = "bunny"
        self.assertIn(first["id"].encode(), self.start())
        self.submit("second bunny")
        self.assertIn(b"New Bunny", self.submit("/new-bunny fresh"))
        saved, = [s for s in self.snapshots() if s["id"] == first["id"]]
        self.assertEqual(len(saved["messages"]), 2)
        self.assertEqual(saved["messages"][0]["content"], "fresh")
        self.assertEqual([s for s in self.snapshots() if s["id"] == normal["id"]], [normal])
        self.assertEqual(requests, [["ordinary"], ["only bunny"], ["only bunny", "second bunny"], ["fresh"]])
        self.assertIsNone(model.error)
        self.finish()

    def test_bunny_tool_space_selection_survives_reset_and_restart(self):
        requests = []
        created = []

        def script(request):
            requests.append(request)
            msg = request["messages"][-1]
            if msg["role"] == "tool":
                payload = json.loads(msg["content"])
                created.append(payload["response"]["space"]["id"])
                return "Space created"
            if msg["content"] == "create":
                return {
                    "id": "space-create", "type": "function",
                    "function": {"name": "bunny_task_space_create", "arguments": json.dumps({"name": "Alpha"})},
                }
            return "OK"

        model = self.model(script)
        self.start("--bunny")
        self.assertIn(b"Space created", self.submit("create"))
        self.assertIn(b"Selected space", self.submit("/space Alpha"))
        self.assertIn(b"New Bunny", self.submit("/new-bunny"))
        self.submit("active")
        self.assertIn(created[0], requests[-1]["messages"][0]["content"])
        self.finish()
        self.start("--bunny")
        self.assertIn(b"Current space: Alpha", self.submit("/space"))
        self.assertIn(b"cleared", self.submit("/space clear"))
        self.assertNotIn("spaceId", self.snapshots()[0])
        self.assertIsNone(model.error)
        self.finish()

    def test_launch_model_applies_only_to_the_startup_session(self):
        server = self.model(lambda request: "ok")
        alternate = server.config().split("custom_provider:\n", 1)[1]
        alternate = alternate.replace("  workflow:", "  alternate:", 1)
        (self.data / "config.yaml").write_text(server.config() + alternate, encoding="utf-8")
        self.start("--model", "custom_provider:alternate/workflow-model")
        self.submit("first")
        first, = self.snapshots()
        self.assertIn("alternate/", first["model"])
        self.assertIn(b"New session", self.submit("/new"))
        self.submit("second")
        second, = [s for s in self.snapshots() if s["id"] != first["id"]]
        self.assertIn("workflow/", second["model"])
        self.finish()
        self.start("--session", second["id"], "--model", "custom_provider:alternate/workflow-model")
        self.assertIn(b"alternate/", self.submit("/status"))
        self.submit("/resume " + first["id"])
        self.assertIn(b"alternate/", self.submit("/status"))
        self.submit("/resume " + second["id"])
        self.assertIn(b"workflow/", self.submit("/status"))
        self.assertIsNone(server.error)
        self.finish()

    def test_resume_only_restores_effort_supported_by_the_active_model(self):
        requests = []

        def script(request):
            requests.append(request.get("reasoning_effort"))
            return "Accepted"

        server = self.model(script)
        primary = server.config() + "        thinking: {effortOptions: [low, high]}\n"
        alternate = primary.split("custom_provider:\n", 1)[1].replace("  workflow:", "  alternate:", 1)
        config = self.data / "config.yaml"
        config.write_text(primary + alternate)
        self.start("--effort", "low")
        self.assertIn(b"Accepted", self.submit("initial chat"))
        first, = self.snapshots()
        self.assertEqual(first["effort"], "low")
        self.submit("/new")
        self.assertIn(b"Accepted", self.submit("fresh chat"))
        self.submit("/resume " + first["id"])
        self.assertIn(b"Accepted", self.submit("restored chat"))
        self.assertIn(b"alternate/", self.submit("/model custom_provider:alternate/workflow-model"))
        self.assertIn(b"Forked session", self.submit("/fork switch"))
        self.assertIn(b"Accepted", self.submit("other provider"))
        self.assertEqual(requests, ["low", None, "low", None])
        branch, = [s for s in self.snapshots() if s["title"] == "switch"]
        self.assertEqual(branch["model"], "custom_provider:alternate/workflow-model")
        self.assertNotIn("effort", branch)

        self.submit("/resume " + first["id"])
        config.write_text(primary.replace("[low, high]", "[high]") + alternate)
        self.assertIn(b"Accepted", self.submit("profile changed"))
        self.assertIsNone(requests[-1])
        saved, = [s for s in self.snapshots() if s["id"] == first["id"]]
        self.assertNotIn("effort", saved)
        self.assertIsNone(server.error)
        self.finish()

    def test_lightweight_keeps_context_without_workspace_or_session_access(self):
        requests = []
        (self.workspace / "AGENTS.md").write_text("workspace-only")
        (self.workspace / "private.txt").write_text("local-only")

        def script(request):
            requests.append(request)
            return "OK"

        model = self.model(script)
        self.start("--mode=lightweight")
        for cmd in ("/review", "/init", "/skills", "/sessions", "/export log.md"):
            self.assertIn(b"unavailable in lightweight", self.submit(cmd))
        self.submit("remember")
        self.submit("again")
        self.assertEqual(len(requests), 2)
        self.assertIn("remember", str(requests[1]["messages"]))
        self.assertNotIn("workspace-only", str(requests))
        self.assertNotIn("local-only", str(requests))
        self.assertFalse(requests[1].get("tools"))
        self.assertEqual(self.snapshots(), [])
        self.assertFalse((self.workspace / "log.md").exists())
        self.assertIsNone(model.error)
        self.finish()

    def test_read_before_overwrite_is_local_to_this_active_conversation(self):
        results = []
        target = self.workspace / "tracked.txt"
        target.write_text("before")

        def script(request):
            message = request["messages"][-1]
            if message["role"] == "tool":
                results.append(message["content"])
                return "Checked"
            operation, _, data = message["content"].partition(" ")
            args = {"path": "tracked.txt"}
            if operation == "write":
                args["content"] = data
            return {
                "id": f"check-{len(results)}", "type": "function",
                "function": {"name": operation, "arguments": json.dumps(args)},
            }

        model = self.model(script)
        self.start()
        self.submit("read initial")
        self.assertIn("before", results[-1])
        self.submit("/btw read side")
        self.submit("/parent")
        self.submit("write accepted")
        self.assertEqual(target.read_text(), "accepted", results[-1])
        self.submit("read again")
        target.write_text("outside")
        self.submit("write rejected")
        self.assertIn("changed", results[-1].lower())
        self.assertEqual(target.read_text(), "outside")
        self.submit("read latest")
        first, = self.snapshots()
        self.submit("/new")
        self.submit("write from-new")
        self.assertIn("before overwriting", results[-1].lower())
        self.submit("/resume " + first["id"])
        self.submit("write from-resume")
        self.assertIn("before overwriting", results[-1].lower())
        self.submit("read before-rewind")
        self.submit("/rewind")
        self.submit("write from-rewind")
        self.assertIn("before overwriting", results[-1].lower())
        self.assertEqual(target.read_text(), "outside")
        self.finish()
        self.start("--bunny")
        self.submit("read before-reset")
        self.submit("/new-bunny")
        self.submit("write from-reset")
        self.assertIn("before overwriting", results[-1].lower())
        self.assertEqual(target.read_text(), "outside")
        for record in self.snapshots():
            self.assertNotIn("observedFiles", record)
            self.assertNotIn("ledger", record)
        self.assertIsNone(model.error)
        self.finish()

    def test_compacted_failure_saves_tool_results_and_retry_does_not_repeat(self):
        requests = []

        def script(request):
            requests.append(request)
            message = request["messages"][-1]
            if len(requests) == 1:
                return "long " * 4800
            if len(requests) == 5:
                return ""
            if message["content"] == "mutate once":
                return {
                    "id": f"change-{len(requests)}", "type": "function",
                    "function": {"name": "bash", "arguments": json.dumps({"command": "printf x >> runs"})},
                }
            return "Finished"

        model = self.model(script)
        self.start("--permission=full")
        for i in range(3):
            self.submit("prepare " + str(i))
        before, = self.snapshots()
        self.assertEqual(len(before["messages"]), 6)
        small = model.config().replace("context: 65536", "context: 4096").replace("output: 4096", "output: 512")
        (self.data / "config.yaml").write_text(small, encoding="utf-8")
        self.submit("mutate once")
        saved, = self.snapshots()
        self.assertEqual(len(saved["messages"]), 6)
        self.assertIn("Summary", saved["messages"][0]["content"])
        self.assertEqual(saved["messages"][-1]["role"], "tool")
        self.assertEqual((self.workspace / "runs").read_text(), "x")
        self.assertIn(b"Finished", self.submit("/retry"))
        self.assertIn("do not repeat", requests[-1]["messages"][-1]["content"])
        self.assertEqual((self.workspace / "runs").read_text(), "x")
        self.assertIsNone(model.error)
        self.finish()

    def test_queued_input_cannot_preapprove_unseen_operations(self):
        ready = threading.Event()
        release = threading.Event()
        next_request = threading.Event()
        completed = threading.Event()

        def script(request):
            count = sum(item["role"] == "tool" for item in request["messages"])
            if count == 0:
                ready.set()
                release.wait(5)
            elif count == 1:
                next_request.set()
            if count >= 2:
                completed.set()
                return "Done"
            return {
                "id": f"approve-{count}", "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({"command": f"touch approved-{count}"})},
            }

        model = self.model(script)
        self.addCleanup(release.set)
        self.start()
        self.send("two approvals\r")
        self.assertTrue(ready.wait(2))
        self.send("yes\ry")
        release.set()
        self.read_until(b"Approve once")
        self.assertFalse(next_request.wait(0.2))
        # A bare Enter also rejects a partial pretyped "y" carried
        # through a canonical-terminal buffer. The extra yes must be
        # discarded before displaying the next, as yet unseen, command.
        self.send("\ryes\r")
        self.assertTrue(next_request.wait(2))
        self.read_until(b"Approve once")
        self.assertFalse(completed.wait(0.2))
        self.send("n\r")
        self.assertIn(b"Done", self.read_until(PROMPT))
        self.assertFalse(any(self.workspace.glob("approved-*")))
        self.assertIsNone(model.error)
        self.finish()

    def test_approval_is_isolated_from_editor_and_restores_input(self):
        requests = []

        def script(request):
            requests.append(request)
            msg = request["messages"][-1]
            if msg["role"] == "tool":
                return "Permission handled"
            return {
                "id": "run-once",
                "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({"command": "touch approved"})},
            }

        model = self.model(script)
        self.start()
        for choice in ("n", "y"):
            self.send("test shell\r")
            self.read_until(b"Approve once")
            self.send(choice + "\r")
            self.assertIn(b"Permission handled", self.read_until(PROMPT))
            self.assertEqual((self.workspace / "approved").exists(), choice == "y")
        self.assertEqual(model.calls, 4)
        self.assertIsNone(model.error)
        self.assertEqual(requests[1]["messages"][-1]["role"], "tool")
        self.finish()

    def save_with_umask(self, data=None, *args):
        env = self.env.copy()
        if data is None:
            del env["MINIMAX_DATA_DIR"]
        else:
            env["MINIMAX_DATA_DIR"] = str(data)
        return subprocess.run(
            [BIN, *args],
            cwd=self.workspace,
            env=env,
            text=True,
            input="/rename Saved\n/quit\n",
            capture_output=True,
            timeout=10,
            umask=0o002,
        )

    def test_private_session_profiles_with_permissive_umask(self):
        home = Path(self.env["HOME"])
        nested = self.data / "nested" / "new"
        self.data.chmod(0o755)
        for override, root, args in [
            (None, home / ".minimax", []),
            (None, home / ".minimax-private", ["--profile", "private"]),
            (nested, nested, []),
            (self.data, self.data, []),
        ]:
            with self.subTest(root=root):
                result = self.save_with_umask(override, *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                files = list((root / "miniblood" / "sessions").glob("*/*.json"))
                self.assertEqual(len(files), 1)
                self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
                mode = 0o755 if root == self.data else 0o700
                self.assertEqual(root.stat().st_mode & 0o777, mode)
                config = root / "config.json"
                config.write_text("{}")
                config.chmod(0o600)
                again = self.save_with_umask(override, *args)
                self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(nested.parent.stat().st_mode & 0o777, 0o700)

    def test_unsafe_session_profiles_are_rejected_without_writes(self):
        link = self.data.with_name("link")
        link.symlink_to(self.data, target_is_directory=True)
        for path in [link, str(link) + "/", link / "nested", self.data]:
            with self.subTest(path=path):
                if path == self.data:
                    self.data.chmod(0o775)
                result = self.save_with_umask(path)
                self.assertIn("Cannot create a private session directory", result.stderr)
                self.assertEqual(list(self.data.iterdir()), [])
        self.assertEqual(self.data.stat().st_mode & 0o777, 0o775)

    def test_pipes_are_plain_and_never_treated_as_local_shell_input(self):
        result = subprocess.run(
            [BIN, "--permission", "full", "--tui-mode", "fullscreen"],
            cwd=self.workspace,
            env=self.env,
            text=True,
            input="/help\n!touch piped\n/copy\n/quit\n",
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("/sessions", result.stdout)
        self.assertNotIn("\x1b", result.stdout + result.stderr)
        self.assertIn("interactive terminal", result.stderr)
        self.assertFalse((self.workspace / "piped").exists())


if __name__ == "__main__":
    unittest.main()
