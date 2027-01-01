"""Black-box run_code contract via a loopback Chat Completions provider.

MCODE_PTC_WORKER selects the native PsychoScript worker. Optional
MCODE_PTC_REFERENCE_BIN and MCODE_PTC_REFERENCE_WORKER run the common
contract against a separately retained QuickJS reference installation.
This suite never installs dependencies.
"""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

sys.dont_write_bytecode = True
from workflows.model import KEY, Model


ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(os.environ.get("MCODE_BIN", ROOT / "mcode")).resolve()
WORKER = os.environ.get("MCODE_PTC_WORKER", "")
SECRET = "ptc-host-only-synthetic-value"
ENGINE = unittest.skipUnless(WORKER, "Set MCODE_PTC_WORKER to test the native PsychoScript worker")
REF_BIN = os.environ.get("MCODE_PTC_REFERENCE_BIN")
REF_WORKER = os.environ.get("MCODE_PTC_REFERENCE_WORKER")
if bool(REF_BIN) != bool(REF_WORKER):
    raise ValueError("Both MCODE_PTC_REFERENCE_BIN and MCODE_PTC_REFERENCE_WORKER are required for comparison")


class ProgramContract:
    reference = False
    binary = BINARY
    worker = WORKER

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="miniblood-ptc-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "project"
        self.work.mkdir()
        (self.work / "one.txt").write_text("first\nneedle Ω\n", encoding="utf-8")
        (self.work / "two.txt").write_text("other\nneedle twice needle\n", encoding="utf-8")
        self.model = Model()
        self.addCleanup(self.model.close)
        self.config = self.root / "provider.yaml"
        self.config.write_text(self.model.config(), encoding="utf-8")
        self.config.chmod(0o600)
        home = self.root / "home"
        home.mkdir(mode=0o700)
        node = shutil.which("node") if self.reference else None
        self.env = {
            "PATH": (str(Path(node).parent) + os.pathsep if node else "") + os.defpath,
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "NO_COLOR": "1",
            "NO_PROXY": "127.0.0.1",
            "ALL_PROXY": self.model.origin,
            "MINIMAX_DATA_DIR": str(home / "profile"),
            "MCODE_PTC_WORKER": self.worker,
            "PTC_SYNTHETIC_SECRET": SECRET,
        }

    def invoke(self, flags=("--ptc",), permission="read", timeout="10s"):
        command = [self.binary, "exec", *flags, "--config", self.config, "--permission", permission,
                   "--max-steps", "3", "--timeout", timeout, "--output-format", "json", "Inspect the files."]
        proc = subprocess.run(command, cwd=self.work, env=self.env, input="", text=True,
                              capture_output=True, timeout=14, umask=0o077)
        if self.model.error:
            raise self.model.error
        for secret in (KEY, SECRET):
            self.assertNotIn(secret, proc.stdout + proc.stderr)
        return proc

    def program(self, code, *, permission="read", **fields):
        """One real provider round trip with a single model-generated run_code call."""
        if not self.worker:
            self.skipTest("Set MCODE_PTC_WORKER to run the guest contract")
        result = []
        self.model.calls = 0

        def script(request):
            functions = [tool["function"] for tool in request.get("tools", [])]
            offered = [f for f in functions if f["name"] == "run_code"]
            self.assertEqual(len(offered), 1)
            params = offered[0]["parameters"]
            self.assertEqual(set(params["required"]), {"code", "description"})
            self.assertEqual(set(params["properties"]), {"code", "description", "timeout_ms", "inputs"})
            if self.model.calls == 0:
                args = dict(code=code, description="Check the PTC contract", **fields)
                return {"id": "ptc-fixture", "type": "function",
                        "function": {"name": "run_code", "arguments": json.dumps(args)}}
            tools = [m for m in request["messages"] if m["role"] == "tool"]
            self.assertEqual(len(tools), 1)
            self.assertEqual(tools[0]["tool_call_id"], "ptc-fixture")
            text = tools[0]["content"]
            self.assertNotIn(KEY, text)
            self.assertNotIn(SECRET, text)
            result.append(text)
            return "checked"

        self.model.script = script
        proc = self.invoke(permission=permission)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["output"], "checked")
        self.assertEqual(self.model.calls, 2)
        return result[0]

    def test_promise_all_reads_and_filtering(self):
        body = """
        const rows = await Promise.all(inputs.paths.map(path => tools.read({path})))
        const [first, missing] = rows
        return {
          ok: rows.filter(r => !r.isError).map(r => r.data.content),
          numbered: first.output.includes('→'),
          meta: [first.status, first.data.kind, first.data.startLine, first.data.lineCount, first.data.totalLines],
          error: [missing.status, missing.isError, missing.error.toolCallId, missing.data, missing.error.code]
        }
        """
        text = self.program(body, inputs={"paths": ["one.txt", "missing.txt", "two.txt"]})
        result = json.loads(text)
        self.assertEqual(result["ok"], ["first\nneedle Ω\n", "other\nneedle twice needle\n"])
        self.assertTrue(result["numbered"])
        # These two deltas were established against the official CLI 0.9.4.
        total = 2 if self.reference else 3
        self.assertEqual(result["meta"], ["complete", "text", 1, 2, total])
        failure = [{}, "PTC_TOOL_ERROR"] if self.reference else [{"kind": "text"}, "PTC_TOOL_EXECUTION_FAILED"]
        self.assertEqual(result["error"], ["failed", True, "ptc-2", *failure])

    def test_search_data_and_paging(self):
        text = self.program("""
        const g = await tools.glob({pattern: '*.txt'})
        const files = await tools.grep({pattern: 'needle'})
        const hits = await tools.grep({pattern: 'needle', output_mode: 'content', context: 1})
        const counts = await tools.grep({pattern: 'needle', output_mode: 'count'})
        const dir = await tools.ls({})
        const page = await tools.read({path: 'one.txt', limit: 1})
        const next = await tools.read({path: 'one.txt', offset: page.truncation.nextOffset})
        return {
          paths: g.data.paths.sort(), entries: dir.data.entries.sort(), files: files.data.files.sort(),
          hits: hits.data.matches.filter(m => m.path === 'one.txt'),
          count: counts.data.counts.find(c => c.path === 'two.txt').count,
          page: [page.status, page.truncation.truncated, page.truncation.hasMore,
                 page.truncation.offsetUnit, page.truncation.nextOffset, next.data.content]
        }
        """)
        result = json.loads(text)
        for key in ("paths", "entries", "files"):
            self.assertEqual(result[key], ["one.txt", "two.txt"])
        self.assertEqual(result["hits"], [{"path": "one.txt", "line": 2, "text": "needle Ω"}])
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["page"], ["complete", False, True, "line", 2, "needle Ω\n"])

    def test_clipped_line_is_not_a_complete_page(self):
        (self.work / "long").write_text("字" * 2100 + "\nmore\n", encoding="utf-8")
        text = self.program("""
        const r = await tools.read({path: 'long', limit: 1})
        return [r.status, r.truncation.truncated, r.truncation.nextOffset,
                r.data.content.trimEnd().length, Object.keys(r.data).sort()]
        """)
        self.assertEqual(json.loads(text), ["truncated", True, 2, 2000,
            ["content", "kind", "lineCount", "startLine", "totalLines"]])

    def test_isolation_frozen_inputs_and_fresh_context(self):
        text = self.program("""
        globalThis.transient = 1
        let changed = false
        try { inputs.items[0].s = 'mutated'; changed = true } catch {}
        let imported = false
        try { await import('node:fs'); imported = true } catch {}
        const names = ['process','require','module','fetch','setTimeout','setInterval',
          'Buffer','crypto','WebAssembly','XMLHttpRequest','Deno','Bun','rpc','__ptcCall']
        return [changed, imported, Object.isFrozen(inputs), Object.isFrozen(inputs.items[0]),
                inputs.items[0].s, names.filter(k => typeof globalThis[k] !== 'undefined'),
                Object.keys(tools).sort()]
        """, inputs={"items": [{"s": "plain\n\"arguments\" ✓"}]})
        self.assertEqual(json.loads(text), [False, False, True, True, 'plain\n"arguments" ✓',
                                            [], ["glob", "grep", "ls", "read"]])
        self.assertEqual(json.loads(self.program("return typeof globalThis.transient")), "undefined")

    def test_restrictions_survive_full_permission(self):
        (self.work / ".env").write_text("protected", encoding="utf-8")
        (self.work / "link").symlink_to(self.config)
        text = self.program("""
        const failures = await Promise.all(['.env', '../provider.yaml', 'link'].map(path => tools.read({path})))
        const forbidden = ['task','task_append','advisor','skill','run_code','mcp__test__echo','todowrite','write','edit','bash']
        for (const name of forbidden) {
          if (typeof tools[name] !== 'undefined') throw Error('Unexpected tool: ' + name)
        }
        return failures.map(r => [r.isError, r.status, r.data])
        """, permission="full")
        data = {} if self.reference else {"kind": "text"}
        self.assertEqual(json.loads(text), [[True, "failed", data]] * 3)

    def test_guest_and_wall_clock_limits(self):
        for body in ("for (;;) {}", "for (;;) await Promise.resolve()"):
            self.assertIn("compute_budget_exceeded", self.program(body), body)
        self.assertIn("timed out", self.program("while (true) {}", timeout_ms=5))
        self.assertIn("guest_error", self.program("return new Uint8Array(1000000000).length"))
        self.assertIn("guest_error", self.program("return new Promise(() => {})"))
        error = self.program("return new Map()")
        prefix = "Error: " if self.reference else ""
        self.assertTrue(error.startswith(prefix + '<ptc_error code="guest_error">'), error)
        self.assertIn("stack overflow", self.program("return (function recurse(){return recurse()})()"))
        self.assertIn("guest_error", self.program("return 1;\x00return 2"))
        self.assertEqual(json.loads(self.program("return inputs.s", inputs={"s": "a\x00b"})), "a\x00b")
        self.assertIn("guest_error", self.program("const x = {}; x.x = x; return x"))
        self.assertEqual(self.program("return;"), "No return value.")

    def test_call_budget_and_console(self):
        body = """
        const rows = await Promise.all(Array.from({length: 101}, () => tools.ls({})))
        return [rows[99].status, rows[100].error.code, rows[100].error.toolCallId]
        """
        self.assertEqual(json.loads(self.program(body)),
                         ["complete", "PTC_TOOL_CALL_LIMIT_EXCEEDED", "ptc-101"])
        text = self.program("console.info('字'.repeat(6000)); return true")
        self.assertIn("[console output truncated]", text)
        self.assertTrue(text.endswith("</ptc_console>\ntrue"))
        self.assertLess(len(text.encode()), 17_000)
        self.assertIn("ptc_bridge_limit", self.program("return 'x'.repeat(2 * 1024 * 1024)"))


class PtcTest(ProgramContract, unittest.TestCase):
    def test_disabled_by_default_and_explicitly(self):
        def script(request):
            self.assertNotIn("run_code", [t["function"]["name"] for t in request["tools"]])
            if self.model.calls == 0:
                # A provider may send a call that was never offered.
                body = {"code": "return 26719", "description": "Unsolicited"}
                return {"id": "disabled", "type": "function",
                        "function": {"name": "run_code", "arguments": json.dumps(body)}}
            replies = [m["content"] for m in request["messages"] if m["role"] == "tool"]
            self.assertEqual(len(replies), 1)
            self.assertIn("Unknown tool: run_code", replies[0])
            return "direct"

        self.model.script = script
        for flags in ((), ("--no-ptc",)):
            with self.subTest(flags=flags):
                self.model.calls = 0
                proc = self.invoke(flags)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout)["output"], "direct")
                self.assertEqual(self.model.calls, 2)

    def test_unavailable_never_searches_the_project(self):
        marker = self.work / "unexpected"
        candidate = self.work / "mcode-psycho"
        candidate.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
        candidate.chmod(0o700)
        self.model.script = lambda request: self.fail("Provider used without an available engine")
        for worker in (None, "mcode-psycho", str(self.root / "absent"), str(candidate)):
            with self.subTest(worker=worker):
                if worker is None:
                    self.env.pop("MCODE_PTC_WORKER", None)
                else:
                    self.env["MCODE_PTC_WORKER"] = worker
                proc = self.invoke()
                self.assertNotEqual(proc.returncode, 0)
                self.assertRegex(proc.stderr + proc.stdout, "MCODE_PTC_WORKER|PsychoScript")
                self.assertFalse(marker.exists())

    @classmethod
    def fixture(cls):
        """Compile a tiny independent native protocol peer once, with no external packages."""
        if not hasattr(cls, "_probe"):
            temp = tempfile.TemporaryDirectory(prefix="miniblood-ptc-probe-")
            cls.addClassCleanup(temp.cleanup)
            directory = Path(temp.name).resolve()
            (directory / "package.blood").write_text(PROBE_PACKAGE, encoding="utf-8")
            (directory / "main.blood").write_text(PROBE_SOURCE, encoding="utf-8")
            binary = directory / "probe"
            blood = os.environ.get("BLOOD_BIN") or shutil.which("blood") or Path.home() / ".blood/bin/blood"
            # An inherited store can redirect Blood to the parent CLI checkout.
            build_env = os.environ.copy()
            build_env.pop("BLOOD_DB", None)
            subprocess.run([blood, "build", "--dev", "-o", binary], cwd=directory, check=True,
                           env=build_env, timeout=120, umask=0o077)
            binary.chmod(0o700)
            cls._probe = binary
        return cls._probe

    @ENGINE
    def test_official_read_pages(self):
        text = self.program("""
        const page = await tools.read({path: 'one.txt', limit: 1})
        const last = await tools.read({path: 'one.txt', offset: 2, limit: 1})
        const empty = await tools.read({path: 'one.txt', offset: 3})
        return [page, last, empty]
        """)
        page, last, empty = json.loads(text)
        self.assertEqual(page["data"], {"kind": "text", "content": "first", "startLine": 1,
                                        "lineCount": 1, "totalLines": 3})
        self.assertEqual(page["output"], "     1→first\n\n[2 more lines in file. Use offset=2 to continue.]")
        self.assertEqual(page["truncation"], {"truncated": False, "hasMore": True,
                                              "nextOffset": 2, "offsetUnit": "line"})
        self.assertEqual(last["data"]["content"], "needle Ω")
        self.assertEqual(last["truncation"]["nextOffset"], 3)
        self.assertEqual(empty["data"], {"kind": "text", "content": "", "startLine": 3,
                                         "lineCount": 0, "totalLines": 3})
        self.assertEqual(empty["output"],
                         "<system-reminder>Warning: the file exists but the contents are empty.</system-reminder>")

    @ENGINE
    def test_empty_file_and_blank_last_segment(self):
        (self.work / "empty").write_text("", encoding="utf-8")
        (self.work / "blank").write_text("alpha\n\nomega", encoding="utf-8")
        empty, past, page = json.loads(self.program("""
        return await Promise.all([tools.read({path: 'empty'}), tools.read({path: 'empty', offset: 2}),
                                  tools.read({path: 'blank', limit: 2})])
        """))
        self.assertEqual(empty["data"], {"kind": "text", "content": "", "startLine": 1,
                                         "lineCount": 0, "totalLines": 1})
        self.assertTrue(past["isError"])
        self.assertEqual(past["error"]["code"], "PTC_TOOL_EXECUTION_FAILED")
        self.assertEqual(page["data"], {"kind": "text", "content": "alpha\n", "startLine": 1,
                                        "lineCount": 1, "totalLines": 3})
        self.assertEqual(page["output"], "     1→alpha\n\n\n[1 more lines in file. Use offset=3 to continue.]")
        self.assertEqual(page["truncation"], {"truncated": False, "hasMore": True,
                                              "nextOffset": 3, "offsetUnit": "line"})

    @ENGINE
    def test_grep_cursor_counts_files_or_matches(self):
        text = self.program("""
        const pages = await Promise.all([{}, {output_mode: 'count'}, {output_mode: 'content'}]
           .map(opts => tools.grep({pattern: 'needle', limit: 1, ...opts})))
        return pages.map(r => [r.truncation.nextOffset, r.truncation.offsetUnit])
        """)
        self.assertEqual(json.loads(text), [[1, "file"], [1, "file"], [1, "match"]])

    @ENGINE
    def test_large_guest_error_keeps_closing_tag(self):
        text = self.program("console.log('log'); throw new Error('字'.repeat(24000))")
        self.assertTrue(text.startswith('<ptc_console>\nlog\n</ptc_console>\n<ptc_error code="guest_error">字'))
        self.assertTrue(text.endswith("[error message truncated to fit 64 KiB.]</ptc_error>"))
        self.assertLessEqual(len(text.encode()), 65536)

    @ENGINE
    def test_sigint_reaps_active_vm(self):
        def script(request):
            self.assertEqual(self.model.calls, 0)
            # An empty loop can exhaust the step budget between /proc polls.
            # Keep the VM executing promise jobs long enough to observe it.
            args = {"code": "for (;;) await Promise.race([1])", "description": "Interrupt this program"}
            return {"id": "cancel", "type": "function",
                    "function": {"name": "run_code", "arguments": json.dumps(args)}}

        self.model.script = script
        command = [self.binary, "exec", "--ptc", "--config", self.config, "--permission", "read",
                   "--timeout", "10s", "--output-format", "json", "Interrupt the program."]
        with subprocess.Popen(command, cwd=self.work, env=self.env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, umask=0o077) as proc:
            try:
                # Wait until the actual VM has exec'd in Bubblewrap's PID namespace.
                # Signalling on the tool-start event could interrupt before spawn.
                deadline = time.monotonic() + 6
                worker = None
                while worker is None and proc.poll() is None and time.monotonic() < deadline:
                    pending = [Path("/proc", str(proc.pid))]
                    while pending and worker is None:
                        for listing in pending.pop().glob("task/*/children"):
                            try:
                                for pid in listing.read_text().split():
                                    child = Path("/proc", pid)
                                    if (child / "exe").samefile(self.worker):
                                        worker = child
                                        break
                                    pending.append(child)
                            except (FileNotFoundError, ProcessLookupError):
                                continue
                    if worker is None:
                        time.sleep(0.01)
                self.assertIsNotNone(worker, "PsychoScript never started")
                proc.send_signal(signal.SIGINT)
                output, err = proc.communicate(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        self.assertEqual(proc.returncode, 130, err)
        self.assertEqual(json.loads(output)["status"], "cancelled")
        self.assertEqual(self.model.calls, 1)
        deadline = time.monotonic() + 1
        while worker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(worker.exists(), "Worker outlived the interrupted CLI")

    @ENGINE
    def test_worker_trust_and_workspace_boundaries(self):
        binary = self.fixture()
        candidate = self.work / "worker"
        shutil.copyfile(binary, candidate)
        candidate.chmod(0o700)
        self.env["MCODE_PTC_WORKER"] = str(candidate)
        self.assertIn("ptc_unavailable", self.program("inspect"))

        sibling = self.root / "project-tools"
        sibling.mkdir(mode=0o700)
        candidate = candidate.rename(sibling / "worker")
        self.env["MCODE_PTC_WORKER"] = str(candidate)
        self.assertTrue(json.loads(self.program("inspect"))["isolated"])

        self.model.script = lambda request: self.fail("Provider contacted for an untrusted worker")
        symlink = self.root / "link"
        symlink.symlink_to(candidate)
        self.env["MCODE_PTC_WORKER"] = str(symlink)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.env["MCODE_PTC_WORKER"] = str(candidate)
        for mode in (0o777, 0o770, 0o600):
            with self.subTest(mode=oct(mode)):
                candidate.chmod(mode)
                self.assertNotEqual(self.invoke().returncode, 0)
        candidate.chmod(0o700)
        os.link(candidate, self.work / "alias")
        self.assertNotEqual(self.invoke().returncode, 0)

    @ENGINE
    def test_remaining_turn_deadline_interrupts_worker(self):
        self.env["MCODE_PTC_WORKER"] = str(self.fixture())
        args = {"code": "stall", "description": "Hanging worker", "timeout_ms": 60000}

        def script(request):
            self.assertEqual(self.model.calls, 0, "A timed-out turn contacted the model again")
            return {"id": "hang", "type": "function",
                    "function": {"name": "run_code", "arguments": json.dumps(args)}}

        self.model.script = script
        start = time.monotonic()
        proc = self.invoke(timeout="1500ms")
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertEqual(self.model.calls, 1)
        self.assertLess(time.monotonic() - start, 4)

    @ENGINE
    def test_host_authorization_and_isolation(self):
        self.env["MCODE_PTC_WORKER"] = str(self.fixture())
        result = json.loads(self.program("inspect", permission="full"))
        self.assertEqual(result.pop("request"), {
            "code": "inspect", "inputs": {}, "tools": ["read", "grep", "glob", "ls"],
            "heapBytes": 67108864, "computeMs": 1000,
        })
        self.assertEqual(result, {"codes": ["PTC_TOOL_DENIED"] * 4, "cleanEnv": True,
                                  "noArgs": True, "cwd": "/", "isolated": True, "readOnly": True})
        self.assertFalse((self.work / "forbidden").exists())

    @ENGINE
    def test_malformed_terminal_reply_and_worker_timeout(self):
        self.env["MCODE_PTC_WORKER"] = str(self.fixture())
        for fault in ("bad", "exit", "extra"):
            with self.subTest(fault=fault):
                self.assertIn("ptc_protocol_error", self.program(fault))
        self.assertIn("ptc_bridge_limit", self.program("limit"))
        start = time.monotonic()
        text = self.program("stall", timeout_ms=1000)
        self.assertIn("probe ready", text)
        self.assertIn("timed out", text)
        self.assertLess(time.monotonic() - start, 4)


if REF_BIN and REF_WORKER:
    class QuickJSReference(ProgramContract, unittest.TestCase):
        reference = True
        binary = Path(REF_BIN).resolve()
        worker = REF_WORKER


PROBE_PACKAGE = r'''Package {
    name: "ptcprobe"
    version: "0.1.0"
    entry: "ptcprobe.main"
    toolchain: "0.0.22"
}
'''

PROBE_SOURCE = r'''namespace ptcprobe

// A protocol fixture, deliberately independent of the JavaScript interpreter.
priv fn read() -> std.json.Value needs { std.sys.Stdio } fails { std.sys.IoError } {
    let line = std.bytes.Bytes.new()
    while line.len() < 1_048_576 {
        if std.sys.Stdio.read_in(mut line)? == 0 { break }
        if line.view_of()[line.len() - 1] == '\n' { break }
    }
    std.json.decode_value_bytes(line.view_of(), 100) ?? .Null
}

priv fn send(line: str) needs { std.sys.Stdio } fails { std.sys.IoError } {
    std.sys.Stdio.write_out("$line\n")?
}

priv fn probe() -> u8 needs { std.sys.Stdio, std.sys.Env, std.sys.Fs, std.sys.Clock } fails { std.sys.IoError } {
    let request = read()?
    let .Str(key) = request.get("code") ?? .Null else { return 3 }
    match key {
        "bad" => send(r#"{"kind":"return","json":"not JSON"}"#)?,
        "extra" => send("{\"kind\":\"empty\"}\ntrailing")?,
        "limit" => send(r#"{"kind":"limit"}"#)?,
        "exit" => {
            send(r#"{"kind":"return","json":"1"}"#)?
            return 2
        },
        "stall" => {
            send(r#"{"kind":"console","line":"probe ready"}"#)?
            let _ = read()?
            std.sys.Clock.sleep(std.time.millis(20_000))
        },
        "inspect" => {
            let codes: Vec<str> = []
            let input = r#"{"path":"forbidden","content":"bad","command":"touch forbidden"}"#
            for name in ["write", "bash", "run_code", "read_file"] {
                let call = std.json.object()
                call.push("kind", .Str("call"))
                call.push("name", .Str(name.clone()))
                call.push("args", .Str(input.clone()))
                send(call.finish().encode())?
                let error = read()?.get("error") ?? .Null
                let .Str(code) = error.get("code") ?? .Null else { return 4 }
                codes.push(code)
            }
            let hidden = true
            for path in ["/proc", "/dev", "/etc", "/home", "/workspace", "/tmp", "/usr", "/bin"] {
                if std.sys.Fs.exists(path)? { hidden = false }
            }
            let result = std.json.object()
            result.push("codes", std.json.Value.parse(std.json.encode(codes)) ?? .Null)
            let env = std.sys.Env.vars_bytes()
            let clean = env.is_empty() || (env.len() == 1 && (std.sys.Env.var("PWD") ?? "") == "/")
            result.push("cleanEnv", .Bool(clean))
            result.push("noArgs", .Bool(std.sys.Env.arg(1).is_none()))
            result.push("cwd", .Str(std.sys.Fs.resolve(".")?))
            result.push("isolated", .Bool(hidden && std.sys.Fs.exists("/worker")?))
            result.push("readOnly", .Bool((try std.sys.Fs.write("/probe", [])).is_err()))
            result.push("request", request)
            let frame = std.json.object()
            frame.push("kind", .Str("return"))
            frame.push("json", .Str(result.finish().encode()))
            send(frame.finish().encode())?
        },
        _ => return 5,
    }
    0
}

pub fn main() -> u8 {
    provide { std.sys.Host } { probe() ?? 1 }
}
'''


if __name__ == "__main__":
    unittest.main()
