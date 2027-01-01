"""Loopback regression tests for resumable writes to a full JSONL pipe."""

import argparse
import contextlib
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time
import unittest

if __package__:
    from . import test_cli as cli
else:
    import test_cli as cli


class RuntimeOutput(unittest.TestCase):
    def setUp(self):
        # Reuse the CLI suite's isolated profile and one-request model.
        self.fixture = cli.Cli()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.answer = "ab☃cd" * 64000
        self.fixture.server.script = [(200, cli.chat(self.answer))]

    @contextlib.contextmanager
    def stream(self, timeout="30s"):
        args = self.fixture.command("exec", "--output-format=stream-json",
                                    "--timeout", timeout, "Emit a large message")
        with subprocess.Popen(args, cwd=self.fixture.work, env=self.fixture.env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, bufsize=0) as proc:
            try:
                yield proc
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def through(self, proc, marker):
        # Leave the remainder of this record in an open, undrained pipe.
        prefix = bytearray()
        deadline = time.monotonic() + 10
        while marker not in prefix:
            ready = select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))[0]
            self.assertTrue(ready, f"Timed out waiting for {marker!r}")
            part = os.read(proc.stdout.fileno(), 8192)
            self.assertTrue(part, f"Stream ended before {marker!r}")
            prefix.extend(part)
        return prefix

    def finish(self, proc, prefix, code):
        suffix, err = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, code, err)
        raw = prefix + suffix
        self.assertTrue(raw.endswith(b"\n"))
        events = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual([e["sequence"] for e in events], list(range(1, len(events) + 1)))
        self.assertEqual(events[-1]["type"], "exec.completed")
        self.assertNotIn("streamDeadline", events[-1]["result"])
        return events

    def test_slow_reader_can_drain_successful_terminal_result(self):
        with self.stream() as proc:
            prefix = self.through(proc, b'"type":"turn.completed"')
            # The success record is larger than a pipe. A successful turn
            # must not inherit the two-second stop grace.
            time.sleep(2.4)
            events = self.finish(proc, prefix, 0)
            self.assertEqual(events[-1]["result"]["output"], self.answer)

    def interrupted(self, cancel):
        with self.stream("30s" if cancel else "2s") as proc:
            prefix = self.through(proc, b'"contentDelta":"')
            if cancel:
                proc.send_signal(signal.SIGINT)
            # Let the interrupt or deadline reach the writer while the
            # incomplete delta is still pending, then resume within grace.
            time.sleep(0.3 if cancel else 2.25)
            events = self.finish(proc, prefix, 130 if cancel else 6)
            self.assertEqual(events[-2]["type"], "turn.failed")
            self.assertEqual(events[-1]["result"]["status"], "cancelled" if cancel else "timeout")
            self.assertEqual(events[-3]["item"]["contentDelta"], self.answer)

    def test_partial_event_then_sigint_then_reader_resumes(self):
        self.interrupted(True)

    def test_partial_event_then_deadline_then_reader_resumes(self):
        self.interrupted(False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--bin", type=Path, default=cli.BIN)
    args, rest = parser.parse_known_args()
    cli.BIN = args.bin.resolve()
    unittest.main(argv=[sys.argv[0], *rest])
