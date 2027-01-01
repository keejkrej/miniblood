"""Exercise an installed native worker over its actual pipes, without a provider."""

from contextlib import contextmanager
import json
import os
import subprocess
import threading
import time
import unittest


WORKER = os.environ.get("MCODE_PTC_WORKER")
TOOLS = ["read", "grep", "glob", "ls"]
if WORKER and not os.path.isabs(WORKER):
    raise ValueError("MCODE_PTC_WORKER must name an absolute path")


def line(value):
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def request(code, **fields):
    return {"code": code, "inputs": {}, "tools": TOOLS, "computeMs": 1000,
            "heapBytes": 64 << 20, **fields}


@contextmanager
def worker():
    with subprocess.Popen([WORKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, cwd="/", env={}) as child:
        # Bound reads too, including a stalled lockstep callback.
        guard = threading.Timer(8, child.kill)
        guard.start()
        try:
            yield child
        finally:
            guard.cancel()
            if child.poll() is None:
                child.kill()


@unittest.skipUnless(WORKER, "Set MCODE_PTC_WORKER to the installed PsychoScript executable")
class PsychoScriptTest(unittest.TestCase):
    def execute(self, code, reply=None, **fields):
        with worker() as proc:
            proc.stdin.write(line(request(code, **fields)))
            proc.stdin.flush()
            while True:
                raw = proc.stdout.readline((1 << 20) + 1)
                self.assertTrue(raw.endswith(b"\n"), raw[:200])
                self.assertLessEqual(len(raw), 1 << 20)
                frame = json.loads(raw)
                if frame["kind"] not in ("call", "console"):
                    break
                self.assertIsNotNone(reply, frame)
                proc.stdin.write(line(reply(frame)))
                proc.stdin.flush()
            self.assertEqual(proc.communicate(timeout=2), (b"", b""))
            self.assertEqual(proc.returncode, 0)
            return frame

    def result(self, *args, **kwargs):
        frame = self.execute(*args, **kwargs)
        self.assertEqual(frame.get("kind"), "return", frame)
        self.assertEqual(set(frame), {"kind", "json"})
        return json.loads(frame["json"])

    def test_isolated_frozen_bindings_and_no_raw_callback(self):
        value = "字\n'\" \0"
        result = self.result("""
            const names = ['process','require','module','fetch','setTimeout','setInterval',
              'Buffer','WebAssembly','XMLHttpRequest','Deno','Bun','rpc','__ptcCall',
              '%ptc.call','%ptc.inputs','%ptc.tools','__ps_module','%import'];
            globalThis.once = 1;
            let changed = false;
            try { inputs.items[0].s = 'x'; changed = true } catch {}
            let imported = false;
            try { await import('node:fs'); imported = true } catch {}
            return [changed, imported, inputs.items[0].s, Object.isFrozen(inputs.items[0]),
                    Object.isFrozen(inputs.items), Object.isFrozen(tools), Object.keys(tools),
                    names.filter(name => typeof globalThis[name] !== 'undefined')];
        """, inputs={"items": [{"s": value}]}, tools=["read", "glob"])
        self.assertEqual(result, [False, False, value, True, True, True, ["read", "glob"], []])
        self.assertEqual(self.result("return typeof once"), "undefined")

    def test_lockstep_calls_and_console_backpressure(self):
        seen = []

        def reply(frame):
            seen.append(frame)
            if frame["kind"] == "console":
                return False
            self.assertEqual(set(frame), {"kind", "name", "args"})
            return {"status": "complete", "data": {"echo": json.loads(frame["args"])}}

        result = self.result(r"""
            console.info('start\0Ω', {count:4});
            const rows = await Promise.all([tools.read({path: 'α\nβ'}), tools.grep({pattern: 'x'}),
                                            tools.glob({pattern: '*.txt'}), tools.ls()]);
            console.warn('muted');
            return rows.map(row => row.data.echo);
        """, reply)
        self.assertEqual(seen[0], {"kind": "console", "line": 'start\\u0000Ω {"count":4}'})
        self.assertEqual([frame["name"] for frame in seen[1:]], TOOLS)
        self.assertEqual(result, [{"path": "α\nβ"}, {"pattern": "x"}, {"pattern": "*.txt"}, {}])

    def test_guest_errors_and_no_value(self):
        self.assertEqual(self.execute("return;"), {"kind": "empty"})
        self.assertIsNone(self.result("return null"))
        for code in ("throw Error('hello')", "return Promise.reject(new Error('hello'))"):
            with self.subTest(code=code):
                self.assertEqual(self.execute(code), {"kind": "error", "message": "hello"})
        for code in ("return new Map()", "const a = {}; a.a = a; return a", "return {constructor: 1}",
                     "return new Promise(() => {})", "return 1;\x00return 2", "return ("):
            with self.subTest(code=code):
                frame = self.execute(code)
                self.assertEqual(frame["kind"], "error", frame)
                self.assertTrue(frame["message"])
        self.assertIn("stack overflow", self.execute("return (function f(){ return f() })()")["message"])

    def test_syntax_frames_use_only_original_guest_lines(self):
        syntax = self.execute("return 1 + ;")
        self.assertEqual(syntax, {"kind": "error", "message":
            "SyntaxError: unexpected token in expression: ';'\n    at run_code.js:1\n\n> 1 | return 1 + ;"})
        for code, number, text in (("const x = 'π';\nconst y = ;\nreturn x", 2, "const y = ;"),
                                   ("let x = 1;\r\nreturn (", 2, "return ("),
                                   ("return (", 1, "return (")):
            with self.subTest(code=code):
                frame = self.execute(code)
                self.assertEqual(frame["kind"], "error")
                detail = frame["message"]
                self.assertIn(f"at run_code.js:{number}\n", detail)
                self.assertIn(f"> {number} | {text}", detail)
                for wrapper in ("use strict", "guest.js", "async function", "| }"):
                    self.assertNotIn(wrapper, detail)
        # A thrown SyntaxError is a guest value, not a compilation diagnostic.
        self.assertEqual(self.execute("throw new SyntaxError('plain')")["message"], "plain")

    def test_active_time_excludes_parent_wait(self):
        def slow_parent(frame):
            self.assertEqual(frame, {"kind": "call", "name": "ls", "args": "{}"})
            time.sleep(0.35)
            return {"status": "complete"}

        self.assertEqual(self.result("return (await tools.ls()).status", slow_parent,
                                     computeMs=200), "complete")
        self.assertEqual(self.execute("for (;;) {}", computeMs=1), {"kind": "timeout"})

    def test_timeout_frame_under_production_process_limits(self):
        # A shorter timer or an unconstrained process can hide arena growth
        # during an endless sequence of already settled promises.
        cmd = ["/usr/bin/prlimit", "--as=268435456:268435456", "--cpu=2:2",
               "--core=0:0", "--fsize=0:0", "--nofile=64:64", "--", WORKER]
        for code in ("for (;;) {}", "for (;;) await Promise.resolve()",
                     "for (;;) await Promise.resolve().then(() => 1)"):
            with self.subTest(code=code):
                proc = subprocess.run(cmd, input=line(request(code)), cwd="/", env={},
                                      timeout=5, capture_output=True)
                self.assertEqual(proc.returncode, 0, proc.stderr[:500])
                self.assertEqual((proc.stdout, proc.stderr), (line({"kind": "timeout"}), b""))

    def test_heap_and_wire_limits(self):
        self.assertEqual(self.execute("return new Uint8Array(1e9).length")["kind"], "error")
        self.assertIn("memory limit", self.execute("return 'x'.repeat(2e6)", heapBytes=1 << 20)["message"])
        for code in ("return 'x'.repeat(2e6)", "console.log('x'.repeat(2e6))",
                     "return await tools.read({path: 'x'.repeat(2e6)})"):
            with self.subTest(code=code):
                self.assertEqual(self.execute(code), {"kind": "limit"})
        # The host allows 100 operations and bounded refusal replies. The
        # worker also caps frames even if the fake parent accepts every call.
        calls = []

        def accept(frame):
            calls.append(frame)
            return {}

        self.assertEqual(self.execute("for (let i=0;i<129;i++) await tools.ls()", accept),
                         {"kind": "limit"})
        self.assertEqual(len(calls), 128)

    def test_request_limit_counts_the_newline_across_pipe_reads(self):
        code = "return inputs.value.length"
        # Replay the old fixed stack field at the exact wire boundary.
        empty = request(code, inputs={"value": ""}, stackBytes=131072)
        size = (1 << 20) - len(line(empty))
        self.assertEqual(self.result(code, inputs={"value": "x" * size}, stackBytes=131072), size)
        oversized = request(code, inputs={"value": "x" * (size + 1)}, stackBytes=131072)
        proc = subprocess.run([WORKER], input=line(oversized), cwd="/", env={},
                              timeout=3, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual((proc.stdout, proc.stderr), (b"", b""))

    def test_malformed_input_and_closed_reply_pipe(self):
        for raw in (b"{", b"{}\n", b"\xff\n", line(request("return 1", tools=["bash"])),
                    line(request("return 1", stackBytes=1)),
                    line(request("return 1", computeMs=1001)), line(request("return 1", inputs=[])),
                    line(request("return 1", heapBytes=1 << 30)), line(request("return 1")) + b"{}\n"):
            with self.subTest(raw=raw):
                proc = subprocess.run([WORKER], input=raw, cwd="/", env={}, timeout=3, capture_output=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual((proc.stdout, proc.stderr), (b"", b""))
        with worker() as proc:
            proc.stdin.write(line(request("return await tools.ls()")))
            proc.stdin.flush()
            self.assertEqual(json.loads(proc.stdout.readline())["kind"], "call")
            self.assertEqual(proc.communicate(timeout=2), (b"", b""))
            self.assertNotEqual(proc.returncode, 0)

    def test_cancellation_while_waiting_for_host(self):
        with worker() as proc:
            proc.stdin.write(line(request("console.log('waiting')")))
            proc.stdin.flush()
            self.assertEqual(json.loads(proc.stdout.readline()), {"kind": "console", "line": "waiting"})
            proc.kill()
            self.assertLess(proc.wait(timeout=2), 0)


if __name__ == "__main__":
    unittest.main()
