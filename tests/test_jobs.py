"""Loopback provider tests for session-owned, sandboxed background commands."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import struct
import subprocess
import termios
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if __package__:
    from .test_sandbox import available
else:
    from test_sandbox import available


BIN = Path(os.environ.get("MCODE_BIN", Path(__file__).resolve().parents[1] / "mcode")).resolve()
KEY = "synthetic-jobs-credential"
DONE = "JOB_PARENT_DONE"
TASK = re.compile(r'<task_background task_id="([^"]+)">')


def background(command, timeout=6000):
    return "bash", {"command": command, "description": "local test", "timeout_ms": timeout,
                    "run_in_background": True}


def request(name, **args):
    return name, args


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        state = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        state.requests.append(body)
        message = body["messages"][-1]
        previous = message.get("content") or ""
        if match := TASK.search(previous):
            state.ids.append(match.group(1))
        if not state.steps:
            self.send_error(400)
            return
        step = state.steps.pop(0)
        if callable(step):
            try:
                step = step(state.ids)
            except Exception as error:
                state.errors.append(error)
                self.send_error(400)
                return
        if step is None:
            result = {"role": "assistant", "content": DONE}
            finish = "stop"
        else:
            name, args = step
            result = {"role": "assistant", "tool_calls": [
                {"id": f"t{len(state.requests)}", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(args)}}]}
            finish = "tool_calls"
        response = {"choices": [{"message": result, "finish_reason": finish}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(response).encode())


def read(ids):
    return request("task_output", task_id=ids[0], wait_ms=2500)


def wait_all(ids):
    return request("task_output", task_ids=ids, wait_ms=3000)


class Jobs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not available():
            raise unittest.SkipTest("background jobs require a working Linux Bubblewrap installation")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        self.work = home / "workspace"
        self.work.mkdir()
        gateway = self.gateway = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        gateway.requests, gateway.steps, gateway.ids, gateway.errors = [], [], [], []
        thread = threading.Thread(target=gateway.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(gateway.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(gateway.shutdown)
        self.config = home / "config.json"
        self.config.write_text(json.dumps({
            "defaultModel": "custom_provider:jobs/local",
            "custom_provider": {"jobs": {
                "api": "openai-completions",
                "options": {"baseURL": f"http://127.0.0.1:{gateway.server_port}/v1", "apiKey": KEY},
                "models": {"local": {}},
            }},
        }))
        self.env = {"HOME": str(home), "PATH": os.defpath, "LANG": "C.UTF-8", "TERM": "xterm",
                    "NO_COLOR": "1", "NO_PROXY": "127.0.0.1", "ALL_PROXY": "http://127.0.0.1:9"}

    def arguments(self, sandbox, permission):
        return ["--config", str(self.config), "--permission", permission,
                "--sandbox", sandbox, "--no-ptc"]

    def invoke(self, steps, sandbox="workspace-write", permission="full"):
        self.gateway.steps = [*steps, None]
        result = subprocess.run(
            [str(BIN), "exec", *self.arguments(sandbox, permission),
             "--timeout", "12s", "--output-format", "json", "Check background work."],
            cwd=self.work, env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=18, check=False,
        )
        self.assertNotIn(KEY, result.stdout + result.stderr)
        if self.gateway.errors:
            self.fail(f"Invalid background receipt: {self.gateway.errors}, {self.responses()}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.gateway.steps)
        self.assertEqual(json.loads(result.stdout)["output"], DONE)
        return self.responses()

    def responses(self):
        return [body["messages"][-1]["content"] for body in self.gateway.requests[1:]]

    def names(self):
        return {t["function"]["name"] for t in self.gateway.requests[0].get("tools", [])}

    def test_progress_cursor_and_metadata_only_batch(self):
        def release(ids):
            (self.work / "continue").touch()
            return request("task_output", task_ids=[ids[0], ids[0], "missing"], wait_ms=40000)

        command = "printf 'one🌍'; while [ ! -f continue ]; do sleep 0.02; done; printf second"
        started, first, replay, batch, second, query = self.invoke([
            background(command), read, lambda ids: request("task_output", task_id=ids[0], offset=0),
            release, read, request("task_query"),
        ])
        self.assertTrue({"bash", "task_output", "task_query", "task_stop"} <= self.names())
        self.assertRegex(started, TASK)
        self.assertIn('status="running"', first)
        self.assertIn('next_offset="7"', first)
        self.assertIn("one🌍", first)
        self.assertIn("one🌍", replay)
        self.assertIn('all_terminal="true"', batch)
        self.assertIn('"status":"not_found"', batch)
        self.assertEqual(batch.count(self.gateway.ids[0]), 1)
        self.assertNotIn("second", batch)
        self.assertIn("second", second)
        self.assertNotIn("one🌍", second)
        self.assertIn('next_offset="13"', second)
        self.assertIn("[bash/succeeded]", query)

    def test_repeated_waits_are_allowed_while_output_advances(self):
        def send(index):
            def step(ids):
                (self.work / f"go{index}").touch()
                return read(ids)
            return step

        command = "; ".join(f"while [ ! -f go{i} ]; do sleep 0.01; done; printf part{i}"
                            for i in range(5))
        _, *pages = self.invoke([background(command), *(send(i) for i in range(5))])
        for i, page in enumerate(pages):
            self.assertIn(f"part{i}", page)

    def test_running_and_queued_stop_with_closed_pipes(self):
        command = "printf ready; exec 1>&- 2>&-; sleep 1.3; printf late > late"
        _, progress, _, queued, running, settled = self.invoke([
            background(command), read, background("printf late > queued"),
            lambda ids: request("task_stop", task_id=ids[1]),
            lambda ids: request("task_stop", task_id=ids[0]), wait_all,
        ])
        self.assertIn("ready", progress)
        self.assertIn('status="canceled"', queued)
        self.assertRegex(running, 'status="(stopping|canceled)"')
        self.assertEqual(settled.count('"status":"canceled"'), 2)
        time.sleep(1.4)
        self.assertFalse((self.work / "late").exists())
        self.assertFalse((self.work / "queued").exists())

    def test_queue_deadline_expires_before_the_worker_is_free(self):
        def release(ids):
            (self.work / "continue").touch()
            return wait_all(ids)

        command = "printf ready; while [ ! -f continue ]; do sleep 0.02; done"
        _, progress, _, batch, recorded, active, finished = self.invoke([
            background(command), read, background("printf late > expired", timeout=175),
            lambda ids: request("task_output", task_ids=[ids[1]], wait_ms=1800),
            lambda ids: request("task_output", task_id=ids[1]),
            lambda ids: request("task_query", task_id=ids[0]), release,
        ])
        self.assertIn("ready", progress)
        self.assertIn('all_terminal="true"', batch)
        self.assertIn('"status":"failed"', batch)
        self.assertIn("<bash_status>Timed out</bash_status>", recorded)
        self.assertIn("in the queue", recorded)
        self.assertIn("[bash/running]", active)
        self.assertIn('all_terminal="true"', finished)
        self.assertFalse((self.work / "expired").exists())

    def test_timeout_preserves_partial_output(self):
        _, status, page = self.invoke([
            background("printf first; exec 1>&- 2>&-; sleep 3", timeout=350), wait_all, read,
        ])
        self.assertIn('"status":"failed"', status)
        self.assertIn("Timed out", page)
        self.assertIn("first", page)

    def test_exec_completion_cancels_pending_command_group(self):
        _, page = self.invoke([
            background("printf ready; (sleep 1; printf late > late) & wait"), read,
        ])
        self.assertIn("ready", page)
        time.sleep(1.1)
        self.assertFalse((self.work / "late").exists())

    def test_terminal_eof_cancels_the_session_worker(self):
        self.gateway.steps = [background("printf active; sleep 1; printf late > late"), read, None]
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 96, 0, 0))
        child = subprocess.Popen(
            [str(BIN), *self.arguments("workspace-write", "full"), "Check background work."],
            cwd=self.work, env=self.env, stdin=slave, stdout=slave, stderr=slave,
        )
        try:
            output = bytearray()
            end = time.monotonic() + 10
            while b"\x1b[?2004h" not in output and time.monotonic() < end and child.poll() is None:
                if select.select([master], [], [], 0.1)[0]:
                    output.extend(os.read(master, 65536))
            self.assertIn(DONE.encode(), output, output[-600:])
            self.assertIn(b"\x1b[?2004h", output)
            self.assertIn("active", self.responses()[-1])
            os.write(master, b"\x04")
            self.assertEqual(child.wait(timeout=5), 0)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
        time.sleep(1.1)
        self.assertFalse((self.work / "late").exists())

    def test_denied_without_sandbox(self):
        [denied] = self.invoke([background("printf never > denied")], sandbox="off")
        self.assertNotIn("task_output", self.names())
        self.assertIn("Error:", denied)
        self.assertFalse((self.work / "denied").exists())

    def test_denied_without_shell_authority(self):
        [denied] = self.invoke([background("printf never > denied")], permission="read")
        self.assertFalse({"bash", "task_output", "task_stop"} & self.names())
        self.assertIn("Error:", denied)
        self.assertFalse((self.work / "denied").exists())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--bin", type=Path, default=BIN)
    options, rest = parser.parse_known_args()
    BIN = options.bin.resolve()
    unittest.main(argv=[sys.argv[0], *rest])
