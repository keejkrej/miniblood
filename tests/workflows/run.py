"""Exercise an mcode executable through both upstream SDKs and real local tools."""

import argparse
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import suppress
from pathlib import Path

sys.dont_write_bytecode = True
from model import MODEL, Model


HERE = Path(__file__).resolve().parent
PIN = "17405ed74dc78f592f16e0e486ec6330f31879fc"
TEST_COMMAND = "node --test --test-reporter=tap clamp.test.mjs"


def content(message):
    value = message.get("content")
    if isinstance(value, list):
        return "".join(part.get("text", "") for part in value)
    return value or ""


def collect_driver(child, payload, model, *, timeout=55):
    """Own the SDK driver's pipes and reap its process, even on a fixture failure."""
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                remaining = max(0, deadline - time.monotonic())
                return child.communicate(payload, timeout=min(1, remaining))
            except subprocess.TimeoutExpired:
                payload = None  # communicate() retains the input on timeout.
                if model.error is not None:
                    raise model.error from None
                if time.monotonic() >= deadline:
                    raise AssertionError(f"SDK timed out after {model.calls} completions") from None
    finally:
        if child.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
        # A detached descendant may keep the other ends open after the group
        # is gone. Discard any remaining output and wait only for our child.
        for pipe in (child.stdin, child.stdout, child.stderr):
            with suppress(BrokenPipeError):
                pipe.close()
        if child.returncode is None:
            child.wait(timeout=2)


def check_repair_result(name, arguments, result):
    """Compare the positive acknowledgement in both provider history and SDK output."""
    if name == "edit":
        expected = f"Successfully replaced 1 block(s) in {arguments['file_path']}."
    elif name == "write":
        size = len(arguments["content"].encode("utf-8"))
        expected = (
            f"Successfully wrote {size} bytes to {arguments['path']} (overwrote existing file)"
        )
    else:
        return
    if content(result) != expected:
        raise AssertionError(f"Expected {expected!r}, received {content(result)!r}")


def check_tap_totals(text, expected):
    """Require one complete pass line and one complete fail line in TAP order."""
    totals = [line for line in text.splitlines() if line.startswith(("# pass ", "# fail "))]
    if totals != expected:
        raise AssertionError(f"Expected TAP totals {expected!r}, received {totals!r}")


def check_tool_history(messages, steps):
    """The clamp script requests one tool per step, immediately followed by its result."""
    history = iter(messages)
    seen = 0
    for message in history:
        if message["role"] == "tool":
            raise AssertionError("Tool result without a preceding call")
        calls = message.get("tool_calls")
        if not calls:
            continue
        if message["role"] != "assistant" or len(calls) != 1 or seen >= len(steps):
            raise AssertionError(f"Unexpected tool call at step {seen + 1}")
        name, arguments, markers = steps[seen]
        seen += 1
        call = calls[0]
        function = call["function"]
        if call["id"] != f"call_{seen}" or call["type"] != "function" or function["name"] != name:
            raise AssertionError(f"Expected {name} call_{seen}")
        try:
            actual = json.loads(function.get("arguments"))
        except (TypeError, ValueError) as error:
            raise AssertionError(f"Invalid {name} arguments at step {seen}") from error
        if actual != arguments:
            raise AssertionError(f"Unexpected {name} arguments at step {seen}: {actual!r}")
        result = next(history, {})
        if result.get("role") != "tool" or result.get("tool_call_id") != call["id"]:
            raise AssertionError(f"Expected the matching tool result immediately after call_{seen}")
        if name == "bash":
            check_tap_totals(content(result), markers)
            continue
        check_repair_result(name, arguments, result)
        for marker in markers:
            if marker not in content(result):
                raise AssertionError(f"{name} result at step {seen} is missing {marker!r}")
    if seen != len(steps):
        raise AssertionError(f"Expected {len(steps)} tool calls, saw {seen}")


def check_completed_tools(calls, steps):
    if len(calls) != len(steps):
        raise AssertionError(f"Expected {len(steps)} completed tools, saw {len(calls)}")
    repaired = False
    for n, (call, (name, arguments, markers)) in enumerate(zip(calls, steps), 1):
        if call["id"] != f"call_{n}" or call["name"] != name:
            raise AssertionError(f"Expected completed {name} call_{n}")
        # 0.9.4 reports status 3 for the intentionally failing test and 2 for success.
        expected_status = 3 if name == "bash" and not repaired else 2
        if call.get("status") != expected_status:
            raise AssertionError(
                f"Expected {name} call_{n} status {expected_status}, got {call.get('status')}"
            )
        if name in ("edit", "write"):
            check_repair_result(name, arguments, call.get("output") or {})
            repaired = True
        elif name == "bash":
            check_tap_totals(content(call.get("output") or {}), markers)


class Workflows(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mcode-workflow-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        # Exercise argv and absolute tool paths with a space in the workspace.
        self.work = self.root / "sample project"
        home, data, scratch = (self.root / name for name in ("home", "data", "tmp"))
        xdg = (home / "config", home / "data", home / "cache")
        for directory in (self.work, home, data, scratch, *xdg):
            directory.mkdir(mode=0o700)

        self.model = Model(managed=True)
        self.addCleanup(self.model.close)
        # A non-default path makes an ignored SDK --config option observable.
        config = self.root / "workflow.yaml"
        config.touch(mode=0o600, exist_ok=False)
        config.write_text(self.model.config(), encoding="utf-8")
        self.audit = self.root / "unexpected-network.log"
        # Allowlist the child environment. Use the upstream Node network guard
        # and route non-loopback curl destinations to the rejecting fixture.
        guard = (args.upstream / "test/network-deny.mjs").as_uri()
        node = shutil.which("node")
        self.env = {
            "PATH": (str(Path(node).parent) + os.pathsep if node else "") + os.defpath,
            "HOME": str(home),
            "TMPDIR": str(scratch),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "MAVIS_DATA_DIR": str(data),
            "LANG": "C.UTF-8",
            "NO_COLOR": "1",
            "ALL_PROXY": self.model.origin,
            "NO_PROXY": "127.0.0.1",
            "NODE_OPTIONS": f"--import={guard}",
            "MCODE_TEST_ALLOWED_ORIGIN": self.model.origin,
            "MCODE_TEST_NETWORK_AUDIT": str(self.audit),
            "MCODE_TEST_MANAGED_OFFLINE": "1",
        }
        self.job = {
            "packages": str(args.upstream / "packages"),
            "bin": str(args.bin),
            "cwd": str(self.work),
            "config": str(config),
            "data": str(data),
            "model": f"custom_provider:workflow/{MODEL}",
        }

    def sdk(self, language, prompt, *, resume=None, ready_fd=None, permission="off"):
        command = [sys.executable, "-B", HERE / "sdk.py"]
        if language == "typescript":
            command = ["node", "--experimental-transform-types", HERE / "sdk.mjs"]
        job = dict(self.job, prompt=prompt, resume=resume, readyFd=ready_fd, permission=permission)
        payload = json.dumps(job)
        # Deliberately start outside the project. Only ThreadOptions.cwd points at it.
        with self.model.invocation():
            child = subprocess.Popen(
                command, cwd=self.root, env=self.env, start_new_session=True, umask=0o077,
                pass_fds=() if ready_fd is None else (ready_fd,),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            output, err = collect_driver(child, payload, self.model)
        if self.audit.exists():
            self.fail(self.audit.read_text()[-2000:])
        if child.returncode:
            self.fail(f"{language} SDK exited {child.returncode}\n{err[-2000:]}")
        return json.loads(output)

    def check_turn(self, turn, expected):
        self.assertTrue(turn["id"])
        self.assertEqual(turn["sessionId"], turn["id"])
        self.assertEqual(turn["result"]["sessionId"], turn["id"])
        self.assertTrue(turn["turnId"])
        self.assertEqual(turn["result"]["turnId"], turn["turnId"])
        self.assertEqual(turn["response"], expected)
        self.assertEqual(turn["result"]["model"]["modelId"], MODEL)
        self.assertFalse(any(item.get("incomplete") for item in turn["items"]))
        messages = [i["text"] for i in turn["items"] if i["type"] == "agent_message"]
        self.assertEqual(messages, [expected])

    def conversation(self, language):
        code = "ORCHID-47"
        remember = f"Remember the marker {code} for my next question."
        ack = "Marker stored ✓"
        other = "This is a new thread. Its marker is TIGER-59."
        recall = "What was the marker? Give just the marker."
        ready, notify = os.pipe()
        self.addCleanup(os.close, ready)
        self.addCleanup(os.close, notify)

        def script(request):
            messages = request["messages"]
            current = self.model.calls
            if current == 1:
                self.assertFalse(
                    any(code in content(m) for m in messages), "The new thread inherited history"
                )
                self.assertTrue(any(m["role"] == "user" and other in content(m) for m in messages))
                return "New marker stored"
            self.assertFalse(
                any("TIGER-59" in content(m) for m in messages),
                "The first thread contains the other thread's marker",
            )
            expected = [("user", remember)]
            if current == 2:
                # Withhold the provider response until the SDK yields its first
                # event. A CLI buffering the entire event stream fails here.
                self.assertTrue(select.select([ready], [], [], 5)[0], "SDK stream did not start")
                expected += [("assistant", ack), ("user", recall)]
            remaining = iter(messages)
            for role, text in expected:
                self.assertTrue(
                    any(m["role"] == role and text in content(m) for m in remaining),
                    f"Missing or out-of-order {role} message {text!r}",
                )
            return code if current == 2 else ack

        self.model.script = script
        first = self.sdk(language, remember)
        self.assertEqual(self.model.calls, 1)
        self.check_turn(first, ack)
        # Resume an older thread from a fresh SDK process. Silently continuing
        # the most recent session must not satisfy this test.
        separate = self.sdk(language, other)
        self.check_turn(separate, "New marker stored")
        self.assertNotEqual(separate["id"], first["id"])
        self.assertEqual(self.model.calls, 2)
        second = self.sdk(language, recall, resume=first["id"], ready_fd=notify)
        self.assertEqual(self.model.calls, 3)
        self.assertEqual(second["id"], first["id"])
        events = second["events"]
        kinds = [event["type"] for event in events]
        self.assertEqual(kinds[:3], ["exec.started", "session.resumed", "turn.started"])
        self.assertEqual(kinds[-2:], ["turn.completed", "exec.completed"])
        result = events[-1]["result"]
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["output"], code)
        self.assertEqual(result["sessionId"], first["id"])
        for field in ("turnId", "runId"):
            self.assertTrue(result[field])
            self.assertNotEqual(result[field], first["result"][field])
        sequence = 0
        for event in events:
            self.assertGreater(event["sequence"], sequence)
            sequence = event["sequence"]
            for field in ("sessionId", "runId", "turnId"):
                self.assertEqual(event[field], result[field])
        messages = [e for e in events if e.get("item", {}).get("type") == "agent_message"]
        self.assertGreaterEqual(len(messages), 2)
        self.assertEqual(messages[0]["type"], "item.started")
        self.assertEqual(messages[-1]["type"], "item.completed")
        self.assertEqual(len({e["item"]["id"] for e in messages}), 1)
        self.assertEqual("".join(e["item"].get("contentDelta", "") for e in messages), code)
        self.assertEqual(messages[-1]["item"]["content"], code)

    def test_python(self):
        self.conversation("python")

    def test_typescript(self):
        self.conversation("typescript")

    def check_tests(self, passing, failing):
        result = subprocess.run(
            TEST_COMMAND.split(), cwd=self.work, env=self.env, timeout=10, umask=0o077,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.assertEqual(result.returncode, 1 if failing else 0, result.stdout)
        check_tap_totals(result.stdout, [f"# pass {passing}", f"# fail {failing}"])

    def clamp(self, modify):
        example = args.upstream / "examples/clamp"
        source = self.work / "clamp.mjs"
        tests = self.work / "clamp.test.mjs"
        original = (example / source.name).read_bytes()
        suite = (example / tests.name).read_bytes()
        source.write_bytes(original)
        tests.write_bytes(suite)
        old = "Math.min(min, Math.max(max, value))"
        new = "Math.min(max, Math.max(min, value))"
        fixed = original.replace(old.encode(), new.encode())
        self.assertNotEqual(original, fixed)
        self.check_tests(1, 2)

        change = {"file_path": str(source), "old_string": old, "new_string": new}
        if modify == "write":
            change = {"path": str(source), "content": fixed.decode()}
        run = {"command": TEST_COMMAND, "timeout_ms": 10_000}
        steps = [
            ("read", {"path": source.name}, [old]),
            ("read", {"path": tests.name}, ["clamp(-3, 0, 10)", "clamp(14, 0, 10)"]),
            ("bash", run, ["# pass 1", "# fail 2"]),
            (modify, change, []),
            ("bash", run, ["# pass 3", "# fail 0"]),
        ]
        prompt = (
            "Read clamp.mjs and clamp.test.mjs. Reproduce the failure, "
            "fix only clamp.mjs and retest."
        )
        answer = "Fixed clamp. All three tests pass."

        def script(request):
            messages = request["messages"]
            step = self.model.calls
            self.assertEqual(tests.read_bytes(), suite, "The original tests changed")
            changed = any(name == modify for name, _, _ in steps[:step])
            self.assertEqual(source.read_bytes(), fixed if changed else original)
            self.assertTrue(any(m["role"] == "user" and prompt in content(m) for m in messages))
            check_tool_history(messages, steps[:step])
            if step == len(steps):
                return answer
            name, params, _ = steps[step]
            self.assertIn(name, [t["function"]["name"] for t in request["tools"]])
            return {
                "id": f"call_{step + 1}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(params)},
            }

        self.model.script = script
        turn = self.sdk("python", prompt, permission="full")
        self.assertEqual(self.model.calls, len(steps) + 1)
        self.check_turn(turn, answer)
        calls = [i["toolCall"] for i in turn["items"] if i["type"] == "tool_call"]
        check_completed_tools(calls, steps)
        self.assertEqual(tests.read_bytes(), suite)
        self.assertEqual(source.read_bytes(), fixed)
        self.check_tests(3, 0)

    def test_clamp_edit(self):
        self.clamp("edit")

    def test_clamp_write(self):
        self.clamp("write")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--upstream", type=Path, default=os.getenv("MCODE_UPSTREAM"),
        help=f"MiniMax Code checkout at {PIN} (defaults to MCODE_UPSTREAM)",
    )
    parser.add_argument(
        "--bin", type=Path, default=HERE.parents[1] / "mcode",
        help="CLI executable or JS entry (defaults to the repository's ./mcode)",
    )
    parser.add_argument("--case", choices=["python", "typescript", "clamp_edit", "clamp_write"])
    args = parser.parse_args()
    if not args.upstream:
        parser.error("Pass --upstream or set MCODE_UPSTREAM to the pinned checkout")
    args.upstream = args.upstream.resolve()
    args.bin = args.bin.resolve()
    if not args.bin.is_file():
        parser.error(f"Missing mcode executable at {args.bin}")
    if args.case != "python" and not shutil.which("node"):
        parser.error("Node is required for TypeScript and clamp checks")
    git = ["git", "--no-optional-locks", "-C", args.upstream]
    try:
        head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    except (OSError, subprocess.CalledProcessError) as error:
        parser.error(f"Cannot read upstream checkout at {args.upstream} ({error})")
    if head != PIN:
        parser.error(f"Expected upstream {PIN}, found {head}")
    dirty = subprocess.check_output([
        *git, "status", "--porcelain", "--", "packages/code-sdk/src",
        "packages/code-sdk-python/src", "examples/clamp", "test/network-deny.mjs",
    ], text=True)
    if dirty:
        parser.error(f"Upstream SDK or fixture files changed\n{dirty}")
    return args


if __name__ == "__main__":
    args = parse_args()
    print(f"SDK source {PIN}\nCLI {args.bin}", flush=True)
    if args.case:
        suite = unittest.TestSuite([Workflows("test_" + args.case)])
    else:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Workflows)
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
