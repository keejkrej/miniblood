"""Regression checks for the workflow runner itself. No CLI or SDK required."""

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True
import model
import run


class RunnerTests(unittest.TestCase):
    def test_workspace_is_private_with_group_writable_host_umask(self):
        case = run.Workflows()
        self.addCleanup(case.doCleanups)
        settings = SimpleNamespace(upstream=run.HERE, bin=Path(sys.executable))
        old = os.umask(0o002)
        try:
            with patch.object(run, "args", settings, create=True):
                case.setUp()
        finally:
            os.umask(old)
        for directory in (case.root, case.work, Path(case.job["data"])):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        for name in ("HOME", "TMPDIR", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME"):
            self.assertEqual(Path(case.env[name]).stat().st_mode & 0o777, 0o700, name)
        self.assertEqual(Path(case.job["config"]).stat().st_mode & 0o777, 0o600)

    def test_timeout_with_detached_pipe_holder(self):
        # A detached grandchild keeps both output pipes open until we release
        # it. Its own watchdog bounds this test even if the runner regresses.
        script = """
import os, select, signal, sys
fd = int(sys.argv[1])
if os.fork():
    signal.alarm(8)
    signal.pause()
    os._exit(0)
os.setsid()
os.write(fd, b'R')
if select.select([fd], [], [], 5)[0] and os.read(fd, 1) == b'?':
    os.write(fd, b'!')
"""
        control, remote = socket.socketpair()
        with control, remote:
            control.settimeout(3)
            driver = subprocess.Popen(
                [sys.executable, "-IBS", "-c", script, str(remote.fileno())],
                env={}, pass_fds=(remote.fileno(),), start_new_session=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            remote.close()
            try:
                self.assertEqual(control.recv(1), b"R")
                model = SimpleNamespace(error=None, calls=0)
                with self.assertRaisesRegex(AssertionError, "timed out"):
                    run.collect_driver(driver, "{}", model, timeout=0.1)
                self.assertEqual(driver.returncode, -signal.SIGKILL)
                self.assertTrue(driver.stdout.closed and driver.stderr.closed)
                # The driver was reaped while its detached descendant still
                # held the pipes. Waiting for EOF would miss this handshake.
                control.sendall(b"?")
                self.assertEqual(control.recv(1), b"!")
            finally:
                driver.kill()
                driver.wait(timeout=2)
                for pipe in (driver.stdin, driver.stdout, driver.stderr):
                    pipe.close()


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.server = model.Model(managed=True)
        self.addCleanup(self.server.close)
        self.server.script = lambda request: "ok"

    def partial_request(self, server, sock):
        entered = threading.Event()
        original = model.Handler.do_POST

        def notify(handler):
            entered.set()
            original(handler)

        with patch.object(model.Handler, "do_POST", notify):
            sock.settimeout(3)
            sock.connect(server.server_address)
            sock.sendall(b"POST /v1/chat/completions HTTP/1.0\r\nContent-Length: 2\r\n\r\n{")
            self.assertTrue(entered.wait(2), "The handler did not start")

    def test_late_body_error_is_reported_by_the_accepting_invocation(self):
        with socket.socket() as sock:
            drain = self.server.drain

            def finish_body():
                sock.sendall(b"!")  # Invalid JSON becomes visible only after driver exit.
                drain()

            with patch.object(self.server, "drain", finish_body):
                with self.assertRaises(json.JSONDecodeError), self.server.invocation():
                    self.partial_request(self.server, sock)
                    self.assertIsNone(self.server.error)
        self.assertEqual(self.server.calls, 0)
        with self.server.invocation():
            conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
            try:
                conn.request(
                    "POST", "/v1/chat/completions", json.dumps({"model": model.MODEL}),
                    {"Authorization": f"Bearer {model.KEY}"},
                )
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.load(response)["choices"][0]["message"]["content"], "ok")
            finally:
                conn.close()
        self.assertEqual(self.server.calls, 1)

    def test_stalled_bodies_share_one_drain_deadline(self):
        self.server.drain_timeout = 0.1
        with socket.socket() as first, socket.socket() as second:
            with self.assertRaisesRegex(TimeoutError, "drain deadline"), self.server.invocation():
                self.partial_request(self.server, first)
                self.partial_request(self.server, second)
                start = time.monotonic()
            self.assertLess(time.monotonic() - start, 2)
            self.assertFalse(any(worker.is_alive() for worker, _ in self.server.workers))
            for sock in (first, second):
                self.assertEqual(sock.recv(1), b"")

    def test_default_model_starts_and_surfaces_final_errors_on_close(self):
        server = model.Model()
        self.addCleanup(server.close)
        with socket.socket() as sock:
            self.partial_request(server, sock)
            sock.sendall(b"!")
            with self.assertRaises(json.JSONDecodeError):
                server.close()

    def test_queued_requests_are_checked_before_returning(self):
        # Stop acceptance before connecting, so the final drain must handle it.
        with socket.socket() as sock:
            with self.assertRaises(json.JSONDecodeError), self.server.invocation():
                self.server.stop.set()
                self.server.listener.join(timeout=2)
                self.assertFalse(self.server.listener.is_alive())
                sock.settimeout(3)
                sock.connect(self.server.server_address)
                sock.sendall(b"POST /v1/chat/completions HTTP/1.0\r\nContent-Length: 2\r\n\r\n{!")
                self.assertEqual(self.server.workers, [])


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.steps = [
            ("read", {"path": "clamp.mjs"}, ["source"]),
            ("bash", {"timeout_ms": 10000, "command": run.TEST_COMMAND}, ["# pass 1", "# fail 2"]),
        ]
        self.history = []
        for n, (name, args, markers) in enumerate(self.steps, 1):
            function = {"name": name, "arguments": json.dumps(args, sort_keys=True, indent=2)}
            call = {"id": f"call_{n}", "type": "function", "function": function}
            self.history.append({"role": "assistant", "tool_calls": [call]})
            self.history.append({
                "role": "tool", "tool_call_id": call["id"], "content": "\n".join(markers),
            })

    def test_arguments_compare_as_json(self):
        run.check_tool_history(self.history, self.steps)

    def test_empty_arguments_are_rejected(self):
        self.history[2]["tool_calls"][0]["function"]["arguments"] = "{}"
        with self.assertRaisesRegex(AssertionError, "arguments"):
            run.check_tool_history(self.history, self.steps)

    def test_malformed_arguments_are_rejected(self):
        self.history[0]["tool_calls"][0]["function"]["arguments"] = "{"
        with self.assertRaisesRegex(AssertionError, "arguments"):
            run.check_tool_history(self.history, self.steps)

    def test_mismatched_result_id_is_rejected(self):
        self.history[1]["tool_call_id"] = "call_2"
        with self.assertRaisesRegex(AssertionError, "result"):
            run.check_tool_history(self.history, self.steps)

    def test_second_call_before_first_result_is_rejected(self):
        first, output, second, final = self.history
        with self.assertRaisesRegex(AssertionError, "result"):
            run.check_tool_history([first, second, output, final], self.steps)

    def test_result_before_its_call_is_rejected(self):
        first, output, second, final = self.history
        with self.assertRaisesRegex(AssertionError, "result"):
            run.check_tool_history([output, first, second, final], self.steps)


class TapTests(unittest.TestCase):
    def setUp(self):
        bash = {"command": run.TEST_COMMAND, "timeout_ms": 10000}
        self.steps = [
            ("bash", bash, ["# pass 1", "# fail 2"]),
            ("edit", {"file_path": "/clamp.mjs"}, []),
            ("bash", bash, ["# pass 3", "# fail 0"]),
        ]
        self.results = [
            "1..3\n# pass 1\n# fail 2\n\n[Exit code 1]",
            "Successfully replaced 1 block(s) in /clamp.mjs.",
            "1..3\r\n# pass 3\r\n# fail 0\r\n",
        ]

    def check_provider(self):
        history = []
        for n, (name, args, _) in enumerate(self.steps, 1):
            function = {"name": name, "arguments": json.dumps(args)}
            call = {"id": f"call_{n}", "type": "function", "function": function}
            history.append({"role": "assistant", "tool_calls": [call]})
            history.append({"role": "tool", "tool_call_id": call["id"],
                            "content": self.results[n - 1]})
        run.check_tool_history(history, self.steps)

    def check_sdk(self):
        calls = []
        for n, (name, _, _) in enumerate(self.steps, 1):
            output = {"content": [{"type": "text", "text": self.results[n - 1]}]}
            calls.append({"id": f"call_{n}", "name": name, "status": 3 if n == 1 else 2,
                          "output": output})
        run.check_completed_tools(calls, self.steps)

    def test_exact_tap_totals_in_both_transcripts(self):
        self.check_provider()
        self.check_sdk()

    def test_inflated_missing_or_duplicate_totals_are_rejected(self):
        for step in (0, 2):
            original = self.results[step]
            for line in self.steps[step][2]:
                for replacement in (line + "0", "", line + "\n" + line):
                    self.results[step] = original.replace(line, replacement)
                    for check in (self.check_provider, self.check_sdk):
                        with self.subTest(check=check.__name__, line=line, replacement=replacement):
                            with self.assertRaises(AssertionError):
                                check()
            self.results[step] = original


class RepairTests(unittest.TestCase):
    def cases(self):
        path = "/project/clamp.mjs"
        yield "edit", {"file_path": path}, f"Successfully replaced 1 block(s) in {path}."
        yield "write", {"path": path, "content": "✓"}, (
            f"Successfully wrote 3 bytes to {path} (overwrote existing file)"
        )

    def test_repair_needs_positive_provider_result(self):
        for name, args, success in self.cases():
            steps = [(name, args, [])]
            function = {"name": name, "arguments": json.dumps(args)}
            call = {"id": "call_1", "type": "function", "function": function}
            before = {"role": "assistant", "tool_calls": [call]}
            result = {"role": "tool", "tool_call_id": "call_1"}
            run.check_tool_history([before, dict(result, content=success)], steps)
            invalid_results = [
                result, dict(result, content="Error: failed to update file"),
                dict(result, content=f"Error: {success}"),
            ]
            if name == "write":
                wrong = success.removesuffix(" (overwrote existing file)")
                invalid_results.append(dict(result, content=wrong))
            for invalid in invalid_results:
                with self.subTest(tool=name, result=invalid), self.assertRaises(AssertionError):
                    run.check_tool_history([before, invalid], steps)

    def test_completed_repair_needs_success_status_and_output(self):
        for name, args, success in self.cases():
            steps = [(name, args, [])]
            output = {"content": [{"type": "text", "text": success}]}
            call = {"id": "call_1", "name": name, "status": 2, "output": output}
            run.check_completed_tools([call], steps)
            for invalid in (
                dict(call, status=3), dict(call, output={}),
                {k: v for k, v in call.items() if k != "status"},
                {k: v for k, v in call.items() if k != "output"},
                dict(call, output={"content": "Error: no repair"}),
            ):
                with self.subTest(tool=name, call=invalid), self.assertRaises(AssertionError):
                    run.check_completed_tools([invalid], steps)


if __name__ == "__main__":
    unittest.main()
