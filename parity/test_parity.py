"""Exercise the gate itself, including failures that should not be normalized away."""

import copy
import hashlib
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import run
from capture import environment, invoke, scrub
from cases import ANSWER, KEY, Step
from compare import alternative, compare, differences, known_differences, summarize
from observe import Output, file_changes, strict_json, workspace_tree
from provider import Handler, Provider, review_contexts
from run import ALL, HERE, load_golden, write_json


def capture_of(steps, errors=None):
    return {"steps": steps, "errors": errors or [], "observations": []}


class ComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.golden = load_golden(HERE / "golden.json")
        cls.rules = strict_json((HERE / "differences.json").read_text())

    def test_reference_replay_and_visible_improvements(self):
        for name, steps in self.golden.items():
            with self.subTest(case=name):
                result = compare(steps, capture_of(copy.deepcopy(steps)), self.rules.get(name))
                self.assertEqual(result["outcome"], "improved" if name in self.rules else "match")
                self.assertNotIn("category", result)

    def test_exact_alternatives_are_separate_from_matches_and_each_other(self):
        groups = {
            "capability_gap": ["exec.json", "exec.standard", "help.root"],
            "policy_change": ["exec.unauthorized", "session.no-latest", "session.unknown", "tool.limit"],
            "native_extension": ["help.exec", "invalid.mode", "invalid.unknown-option"],
            "identity": ["version"],
        }
        results = {}
        for name, rule in self.rules.items():
            expected = self.golden[name]
            accepted = alternative(expected, rule)
            result = compare(expected, capture_of(accepted), rule)
            self.assertEqual(result["outcome"], "known_difference")
            self.assertTrue(result["differences"])
            self.assertFalse(result["unexpected"])
            self.assertEqual(result["reason"], rule["reason"])
            self.assertEqual(summarize({name: result}, strict=True)[1], 1)
            results[name] = result
            for index in range(len(rule["changes"])):
                with self.subTest(case=name, change=index):
                    stale = copy.deepcopy(rule)
                    stale["changes"][index]["from"] = {"unrecognized": True}
                    with self.assertRaisesRegex(ValueError, "stale"):
                        alternative(expected, stale)
        self.assertEqual(known_differences(results),
                         {key: {"count": len(names), "cases": names} for key, names in groups.items()})
        counts, code = summarize(results)
        self.assertEqual((counts["match"], counts["known_difference"], code), (0, len(self.rules), 0))

    def test_missing_and_added_names_are_explanatory_only(self):
        native = ["edit", "glob", "grep", "ls", "read", "task", "task_append", "todowrite", "write"]
        missing = ["bash", "mcp_invoke", "skill", "task_output", "task_query",
                   "task_stop", "tool_search", "web_fetch", "web_search"]
        for name, key in (("exec.json", "catalog"), ("exec.standard", "offered")):
            expected, rule = self.golden[name], self.rules[name]
            accepted = alternative(expected, rule)
            self.assertEqual(accepted[0]["calls"][0][key], native)
            result = compare(expected, capture_of(accepted), rule)
            self.assertEqual(result["nameChanges"],
                             {f"/0/calls/0/{key}": {"missing": missing, "added": ["ls"]}})
            previous = [tool for tool in native if tool != "task_append"]
            for bad in (previous, native[:-1], ["bash", *native], [*native, "unexpected"],
                        [*native, "write"], list(reversed(native)), None):
                with self.subTest(name=name, tools=bad):
                    actual = copy.deepcopy(accepted)
                    actual[0]["calls"][0][key] = bad
                    result = compare(expected, capture_of(actual), rule)
                    self.assertEqual(result["outcome"], "regression")
                    self.assertTrue(result["unexpected"])
                    self.assertNotIn("category", result)

    def test_previous_bridge_help_cannot_match_the_migration_build(self):
        expected, rule = self.golden["help.root"], self.rules["help.root"]
        variant = alternative(expected, rule)
        measured = compare(expected, capture_of(variant), rule)["nameChanges"]
        self.assertEqual(measured["/0/stdout/commands"],
                         {"missing": ["login", "logout", "update"], "added": ["session"]})
        self.assertEqual(measured["/0/stdout/options"]["missing"], ["--computer-use"])
        variant[0]["stdout"]["commands"].remove("session")
        previous = compare(expected, capture_of(variant), rule)
        self.assertEqual(previous["outcome"], "regression")
        self.assertEqual(previous["unexpected"][0]["expected"], "session")
        self.assertEqual(previous["unexpectedNameChanges"],
                         {"/0/stdout/commands": {"missing": ["session"], "added": []}})
        self.assertEqual(known_differences({"help.root": previous})["capability_gap"]["count"], 0)

    def test_conditional_differences_cannot_hide_adjacent_drift(self):
        for name, path, value in (
            ("help.root", ["stdout", "usage"], "different usage"),
            ("help.exec", ["stdout", "options"], ["--sandbox"]),
            ("invalid.mode", ["stderr", "diagnostic"], "other error"),
            ("invalid.unknown-option", ["exit"], 2),
            ("session.no-latest", ["stderr"], "no history\n"),
            ("session.unknown", ["calls"], [{}]),
            ("exec.unauthorized", ["stdout", "error", "retryable"], 0),
            ("exec.unauthorized", ["stdout", "error", "message"], "Fixture rejection"),
            ("exec.unauthorized", ["stdout", "error", "category"], "other"),
            ("exec.unauthorized", ["stdout", "usageIncomplete"], False),
            ("exec.unauthorized", ["files"], {"failed.txt": "partial"}),
            ("exec.json", ["calls", 0, "store"], True),
            ("exec.standard", ["calls", 0, "context"], []),
        ):
            with self.subTest(name=name, path=path):
                expected, rule = self.golden[name], self.rules[name]
                actual = alternative(expected, rule)
                target = actual[0]
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                result = compare(expected, capture_of(actual), rule)
                self.assertEqual(result["outcome"], "regression")
                self.assertTrue(result["unexpected"])
                self.assertEqual(summarize({name: result})[1], 1)

    def test_authentication_code_requires_an_absent_upstream_field(self):
        expected, rule = self.golden["exec.unauthorized"], self.rules["exec.unauthorized"]
        for value in (None, "authentication", {"$absent": True}):
            stale = copy.deepcopy(expected)
            stale[0]["stdout"]["error"]["code"] = value
            with self.assertRaisesRegex(ValueError, "absent-field"):
                alternative(stale, rule)
        actual = alternative(expected, rule)
        del actual[0]["stdout"]["error"]["code"]
        self.assertEqual(compare(expected, capture_of(actual), rule)["outcome"], "regression")

    def test_rules_reject_wildcards_loose_scopes_and_ambiguous_edits(self):
        expected = self.golden["exec.json"]
        for update in ({"path": [0, "calls", "*", "catalog"]},
                       {"path": [0, "calls", -1, "catalog"]},
                       {"path": [0, "calls", False, "catalog"]},
                       {"path": [0, "calls"], "from": expected[0]["calls"], "to": []},
                       {"path": [0, "stdout"], "from": expected[0]["stdout"], "to": "any"},
                       {"remove": True}):
            rule = copy.deepcopy(self.rules["exec.json"])
            rule["changes"][0].update(update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                alternative(expected, rule)
        for update in ({"category": "ignore"}, {"reason": ""}, {"skip": True}):
            rule = {**self.rules["exec.json"], **update}
            with self.assertRaisesRegex(ValueError, "category"):
                alternative(expected, rule)

    def test_mutations_fail(self):
        for name, path, value in (
            ("exec.json", ["exit"], 1),
            ("exec.json", ["stdout", "status"], "failed"),
            ("exec.json", ["stdout", "output"], "wrong answer"),
            ("exec.json", ["stdout", "usage", "inputTokens"], 11),
            ("exec.json", ["stdout", "usageIncomplete"], 0),
            ("exec.json", ["calls", 0, "messages", 0, "text"], "wrong prompt"),
            ("exec.json", ["calls", 0, "auth"], "wrong"),
            ("exec.json", ["calls", 0, "store"], True),
            ("exec.json", ["calls", 0, "stream_options", "include_usage"], False),
            ("exec.prompts", ["calls", 0, "context"], []),
            ("exec.stream", ["stdout", 1, "type"], "session.resumed"),
            ("exec.stream", ["stdout", -1, "result", "turnId"], "<turnId-2>"),
            ("tool.read", ["calls", 1, "messages", -1, "text"], "not the file"),
            ("tool.write", ["files", "generated.txt"], "wrong bytes\n"),
            ("review.finding", ["stdout", "output", "findings", 0, "startLine"], 2),
            ("review.pass", ["calls", 0, "review"], []),
            ("review.ranges", ["calls", 0, "review", 0, "manifest", "changedFiles", 0, "path"],
             "wrong.txt"),
            ("review.ranges", ["calls", 0, "review", 0, "manifest", "changedFiles", 0, "status"],
             "added"),
            ("review.ranges", ["calls", 0, "review", 0, "manifest", "changedFiles", 0,
                               "ranges", 1, "endLine"], 12),
            ("schema.mismatch", ["stderr"], ""),
            ("invalid.no-prompt", ["calls"], [{"unexpected": True}]),
        ):
            with self.subTest(name=name, path=path):
                expected = self.golden[name]
                actual = copy.deepcopy(expected)
                target = actual[0]
                for part in path[:-1]:
                    target = target[part]
                target[path[-1]] = value
                result = compare(expected, capture_of(actual), self.rules.get(name))
                self.assertEqual(result["outcome"], "regression")
                self.assertEqual(summarize({name: result})[1], 1)

    def test_chat_option_omissions_are_significant(self):
        for field in ("store", "stream_options", "include_usage"):
            expected = self.golden["exec.json"]
            actual = copy.deepcopy(expected)
            call = actual[0]["calls"][0]
            del (call["stream_options"] if field == "include_usage" else call)[field]
            self.assertEqual(compare(expected, capture_of(actual))["outcome"], "regression")
        for field, value in (("store", False), ("stream_options", {})):
            expected = self.golden["config.compat"]
            actual = copy.deepcopy(expected)
            actual[0]["calls"][0][field] = value
            self.assertEqual(compare(expected, capture_of(actual))["outcome"], "regression")

    def test_exact_cost_exception_cannot_hide_a_limit_or_event_regression(self):
        expected, rule = self.golden["tool.limit"], self.rules["tool.limit"]
        variant = alternative(expected, rule)
        result = compare(expected, capture_of(variant), rule)
        self.assertEqual(result["outcome"], "known_difference")
        self.assertTrue(result["differences"])
        self.assertEqual(summarize({"limit": result})[1], 0)
        self.assertEqual(summarize({"limit": result}, strict=True)[1], 1)
        for key in ("exit", "event", "status", "usage", "call"):
            with self.subTest(key=key):
                actual = copy.deepcopy(variant)
                if key == "exit":
                    actual[0]["exit"] = 0
                elif key == "event":
                    actual[0]["stdout"][-2]["type"] = "turn.completed"
                elif key == "status":
                    actual[0]["stdout"][-1]["result"]["status"] = "succeeded"
                elif key == "usage":
                    actual[0]["stdout"][-1]["result"]["usage"]["totalTokens"] = 99
                else:
                    actual[0]["calls"] = []
                self.assertEqual(compare(expected, capture_of(actual), rule)["outcome"], "regression")

    def test_stale_allowance_and_capture_failure(self):
        expected = copy.deepcopy(self.golden["version"])
        expected[0]["stdout"] = "0.9.5\n"
        with self.assertRaisesRegex(ValueError, "stale"):
            compare(expected, capture_of(expected), self.rules["version"])
        result = compare(expected, capture_of(expected, ["timed out"]))
        self.assertEqual(result["outcome"], "error")
        self.assertEqual(summarize({"version": result})[1], 1)

    def test_absence_and_types_are_significant(self):
        self.assertTrue(list(differences({"result": None}, {})))
        self.assertTrue(list(differences({"count": True}, {"count": 1})))
        self.assertTrue(list(differences([], [None])))
        self.assertFalse(list(differences({"a": 1, "b": 2}, {"b": 2, "a": 1})))

    def test_stale_snapshot_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "stale.json"
            snapshot = strict_json((HERE / "golden.json").read_text())
            snapshot["metadata"]["fixtureSha256"] = "stale"
            path.write_text(json.dumps(snapshot))
            with self.assertRaisesRegex(ValueError, "stale"):
                load_golden(path)

    def test_observations_cannot_be_changed_with_valid_fixture_metadata(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "tampered.json"
            for name, keys, replacement, reason in (
                ("tool.write", ["files"], {}, "workspace effects"),
                ("tool.edit", ["calls", 1, "messages", -1, "text"], "Tool failed", "successful edit"),
                ("exec.json", ["stdout", "output"], "mutated", "scripted answer"),
                ("schema.mismatch", ["stderr"], "", "missing diagnostic"),
                ("schema.mismatch", ["stderr"], "mcode exec succeeded", "wrong diagnostic status"),
                ("schema.mismatch", ["stdout", "status"], "succeeded", "result status"),
                ("schema.mismatch", ["stdout", "usageIncomplete"], True, "usage accounting"),
                ("exec.json", ["stdout", "usage", "cacheReadTokens"], 4, "usage accounting"),
                ("invalid.steps", ["stderr"], "unexpected panic", "wrong diagnostic status"),
                ("invalid.mode", ["stderr"], "error: invalid input", "missing CLI usage"),
                ("help.root", ["stdout", "commands"], [], "unapproved snapshot observations"),
                ("exec.json", ["stdout", "model", "variant"], "drift", "unapproved snapshot observations"),
            ):
                with self.subTest(case=name, keys=keys):
                    snapshot = strict_json((HERE / "golden.json").read_text())
                    target = snapshot["cases"][name][0]
                    for part in keys[:-1]:
                        target = target[part]
                    target[keys[-1]] = replacement
                    write_json(path, snapshot)
                    with self.assertRaisesRegex(ValueError, reason):
                        load_golden(path)

    def test_failed_snapshot_write_preserves_previous_capture(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "snapshot.json"
            path.write_text("previous")
            with patch.object(Path, "write_text", side_effect=OSError("quota exceeded")):
                with self.assertRaises(OSError):
                    write_json(path, {"new": "capture"})
            self.assertEqual(path.read_text(), "previous")
            self.assertEqual(list(Path(root).iterdir()), [path])


class NormalizationTests(unittest.TestCase):
    def test_only_the_review_run_identity_is_opaque(self):
        cases = load_golden(HERE / "golden.json")
        expected = cases["review.ranges"][0]["calls"][0]["review"]
        payload = copy.deepcopy(expected[0]["manifest"])
        payload["reviewRunId"] = "run-555"
        reminder = "<review-context>\n" + json.dumps(payload) + "\n</review-context>"
        self.assertEqual(list(review_contexts(reminder, "user")), expected)
        self.assertEqual(list(review_contexts("demo.txt staged.txt untracked.txt", "user")), [])
        malformed = "<review-context>demo.txt</review-context>"
        self.assertNotEqual(list(review_contexts(malformed, "user")), expected)
        empty_id = reminder.replace("run-555", "")
        self.assertNotEqual(list(review_contexts(empty_id, "user")), expected)

    def test_aliases_preserve_identity_and_leave_user_data_alone(self):
        output = Output()
        a = output.frame({"sessionId": "s1", "runId": "r1", "durationMs": 3,
                          "output": {"sessionId": "literal", "durationMs": 21}})
        b = output.frame({"sessionId": "s1", "runId": "r2", "durationMs": 200})
        self.assertEqual(a["sessionId"], b["sessionId"])
        self.assertNotEqual(a["runId"], b["runId"])
        self.assertEqual(a["durationMs"], b["durationMs"])
        self.assertEqual(a["output"], {"sessionId": "literal", "durationMs": 21})
        with self.assertRaises(ValueError):
            Output().frame({"turnId": " "})

    def test_jsonl_framing_and_clocks(self):
        first = '{"sequence":1,"timestampMs":7,"type":"exec.started"}\n'
        second = '{"sequence":2,"timestampMs":8,"type":"turn.started"}\n'
        self.assertEqual(len(Output().stream(first + second)), 2)
        for invalid in (second, first.rstrip(), first + "\n", first + first, first + "junk\n",
                        first + second.replace(":8", ":6"), first.replace(":7", ":-2")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                Output().stream(invalid)
        for invalid in ('{"usage":1,"usage":2}', '{"usage":NaN}'):
            with self.assertRaises(ValueError):
                strict_json(invalid)

    def test_no_inherited_credentials_or_proxies(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "real", "HTTPS_PROXY": "secret",
                                     "MINIMAX_PROFILE": "custom", "NODE_OPTIONS": "ambient"}):
            env = environment(Path("/scratch"))
        for key in ("OPENAI_API_KEY", "HTTPS_PROXY", "MINIMAX_PROFILE", "NODE_OPTIONS"):
            self.assertNotIn(key, env)
        self.assertEqual(env["MINIMAX_DATA_DIR"], "/scratch/data")
        self.assertNotIn(KEY, json.dumps(scrub({"out": KEY}, "/scratch", "fixture-url")))

    def test_file_creation_removal_and_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "old").write_text("before")
            before = workspace_tree(root)
            (root / "old").unlink()
            (root / "new").write_bytes(b"after\n")
            (root / "link").symlink_to("old")
            self.assertEqual(file_changes(before, workspace_tree(root)),
                             {"old": None, "new": "after\n", "link": {"symlink": "old"}})


class TransportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.server = Provider(ALL["exec.text"], self.root)
        self.addCleanup(self.server.server_close)
        self.step = self.server.case.steps[0]

    def post(self, auth=KEY, **options):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        try:
            body = {"model": "fixture-model", "messages": [{"role": "user", "content": "ping"}],
                    **options}
            conn.request("POST", "/v1/chat/completions", json.dumps(body),
                         {"Authorization": "Bearer " + auth})
            response = conn.getresponse()
            return response.status, response.headers["Content-Type"], response.read().decode()
        finally:
            conn.close()

    def test_json_and_wrong_auth(self):
        with self.server.invocation(self.step) as state:
            status, mime, body = self.post(stream=False)
            self.assertEqual((status, mime), (200, "application/json"))
            reply = json.loads(body)
            self.assertEqual(reply["choices"][0]["message"]["content"], ANSWER)
            self.assertEqual(reply["usage"]["total_tokens"], 15)
            self.assertEqual(self.post(auth="wrong")[0], 400)
        self.assertEqual(len(state.calls), 1)
        self.assertEqual(len(state.errors), 1)

    def test_catalogs_capture_sorted_unique_names_without_request_order(self):
        pair = [{"function": {"name": name}} for name in ("write", "read")]
        for case, key in (("exec.json", "catalog"), ("exec.standard", "offered")):
            with self.subTest(case=case):
                self.server.case = ALL[case]
                with self.server.invocation(ALL[case].steps[0]) as state:
                    self.assertEqual(self.post(tools=pair)[0], 200)
                    self.assertEqual(self.post(tools=pair[::-1])[0], 200)
                    self.assertEqual(self.post(tools=[pair[0], pair[0]])[0], 400)
                self.assertEqual([call[key] for call in state.calls], [["read", "write"]] * 2)
                self.assertEqual([request["tools"] for request in state.wire], [["read", "write"]] * 2)
                self.assertIn("duplicate tool names", state.errors[0])

    def test_conflicting_token_caps_cannot_hide_behind_a_matching_cap(self):
        with self.server.invocation(self.step) as state:
            for fields in ({"max_tokens": 2048}, {"max_completion_tokens": 2048},
                           {"max_tokens": 2048, "max_completion_tokens": 2048}):
                self.assertEqual(self.post(**fields)[0], 200)
        self.assertFalse(state.errors)
        self.assertEqual([call["maxTokens"] for call in state.calls], [2048] * 3)
        for value in (8, "2048", None, 2048.0):
            with self.subTest(value=value), self.server.invocation(self.step) as state:
                status, _, _ = self.post(max_completion_tokens=2048, max_tokens=value)
                self.assertEqual(status, 400)
                self.assertFalse(state.calls)
                self.assertIn("conflicting token caps", state.errors[0])

    def test_sse_usage_is_opt_in_and_fields_keep_their_presence_and_value(self):
        commands = (
            {},
            {"store": False, "stream_options": {}},
            {"store": None, "stream_options": None},
            {"stream_options": {"include_usage": None}},
            {"store": True, "stream_options": {"include_usage": False}},
            {"store": False, "stream_options": {"include_usage": True}},
        )
        with self.server.invocation(self.step) as state:
            for options in commands:
                status, mime, body = self.post(stream=True, **options)
                self.assertEqual((status, mime), (200, "text/event-stream"))
                self.assertTrue(body.endswith("data: [DONE]\n\n"))
                chunks = [json.loads(chunk[6:]) for chunk in body.split("\n\n")[:-2]]
                self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], ANSWER)
                expected = (options.get("stream_options") or {}).get("include_usage") is True
                self.assertEqual(any("usage" in chunk for chunk in chunks), expected)
        self.assertFalse(state.errors)
        self.assertEqual(len(commands), len(state.calls))
        for call, expected in zip(state.calls, commands):
            self.assertEqual({k: call[k] for k in ("store", "stream_options") if k in call}, expected)

    def test_bad_content_length_is_rejected_before_body_read(self):
        for size in (-1, 0, 4 * 1024 * 1024 + 1):
            with self.subTest(size=size), self.server.invocation(self.step) as state:
                conn = http.client.HTTPConnection(*self.server.server_address, timeout=1)
                try:
                    conn.request("POST", "/v1/chat/completions", headers={"Content-Length": str(size)})
                    self.assertEqual(conn.getresponse().status, 400)
                finally:
                    conn.close()
            self.assertIn("missing or excessive request body", state.errors[0])
            self.assertFalse(state.calls)

    def partial_request(self, sock):
        entered = threading.Event()
        original = Handler.do_POST

        def notify(handler):
            entered.set()
            original(handler)

        with patch.object(Handler, "do_POST", notify):
            sock.settimeout(3)
            sock.connect(self.server.server_address)
            sock.sendall(b"POST /v1/chat/completions HTTP/1.0\r\nContent-Length: 2\r\n\r\n{")
            self.assertTrue(entered.wait(2), "handler did not start")

    def test_late_invalid_body_belongs_only_to_the_invocation_that_accepted_it(self):
        with socket.socket() as sock:
            drain = self.server.drain

            def finish_late():
                sock.sendall(b"!")  # complete the malformed JSON only after the CLI has exited
                drain()

            with patch.object(self.server, "drain", finish_late):
                with self.server.invocation(self.step) as first:
                    self.partial_request(sock)
                    self.assertFalse(first.errors)
            self.assertIn("invalid provider request", first.errors[0])
            self.assertFalse(first.calls)
        with self.server.invocation(Step(("exec", "next"), answer="SECOND")) as second:
            status, _, body = self.post()
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "SECOND")
        self.assertEqual(len(second.calls), 1)
        self.assertEqual(len(first.errors), 1)
        self.assertFalse(second.errors)

    def test_stalled_body_is_closed_before_snapshot(self):
        self.server.drain_timeout = 0.1
        start = time.monotonic()
        with socket.socket() as sock:
            with self.server.invocation(self.step) as state:
                self.partial_request(sock)
        self.assertLess(time.monotonic() - start, 2)
        self.assertIn("provider request did not finish in time", state.errors)
        self.assertFalse(any(worker.is_alive() for worker, _ in self.server.workers))


class WatchdogTests(unittest.TestCase):
    def test_batch_timeout_reaps_all_running_cli_groups_in_environment_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = root / "mcode"
            fake.write_text(
                f"#!{sys.executable}\n"
                "import os, signal, sys, time\n"
                "from pathlib import Path\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "Path(__file__).with_name(sys.argv[1] + '.pid').write_text(str(os.getpid()))\n"
                "time.sleep(20)\n")
            fake.chmod(0o700)
            try:
                result = subprocess.run(
                    [sys.executable, "-B", HERE / "run.py", "--isolation", "environment",
                     "--candidate", fake, "--case", "version", "--case", "help.root",
                     "--jobs", "2", "--timeout", "30", "--batch-timeout", "2", "--report", "-"],
                    capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("watchdog", json.loads(result.stdout)["error"])
                self.assertEqual({p.name for p in root.glob("*.pid")}, {"--version.pid", "--help.pid"})
                for path in root.glob("*.pid"):
                    with self.subTest(command=path.stem), self.assertRaises(ProcessLookupError):
                        os.kill(int(path.read_text()), 0)
            finally:
                for path in root.glob("*.pid"):
                    try:
                        os.kill(int(path.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_process_timeout_is_not_a_reference_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            code, _, _ = invoke(sys.executable, ["-c", "import time; time.sleep(3)"], "",
                                environment(Path(directory)), directory, 0.1)
            self.assertEqual(code, "timed_out")

    def test_detached_pipe_holder_cannot_block_inner_or_outer_cleanup(self):
        for outer in (False, True):
            with self.subTest(outer=outer), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                pid_file = root / "detached.pid"
                script = root / "capture.py"
                script.write_text(
                    "import signal, subprocess, sys, time\n"
                    "from pathlib import Path\n"
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'], "
                    "start_new_session=True)\n"
                    f"Path({str(pid_file)!r}).write_text(str(child.pid))\n"
                    "print('partial output', flush=True)\n"
                    "time.sleep(10)\n")
                start = time.monotonic()
                try:
                    if outer:
                        args = SimpleNamespace(timeout=10, jobs=1, batch_timeout=0.5)
                        with patch.object(run, "HERE", root), self.assertRaisesRegex(ValueError, "watchdog"):
                            run.capture(Path(sys.executable), ["version"], [], args)
                    else:
                        code, out, _ = invoke(sys.executable, [str(script)], "",
                                              environment(root), root, 0.5)
                        self.assertEqual(code, "timed_out")
                        self.assertIn(b"partial output", out)
                    self.assertTrue(pid_file.exists(), "detached test child did not start")
                    self.assertLess(time.monotonic() - start, 4)
                finally:
                    if pid_file.exists():
                        try:
                            os.kill(int(pid_file.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass


class GateTests(unittest.TestCase):
    def test_catalog_diagnostics_count_only_matches_and_preserve_the_verdict(self):
        def step(*catalogs):
            return {"requests": [{"tools": names} for names in catalogs]}

        def match(observed, expected):
            return {"outcome": "match", "observations": observed, "referenceObservations": expected}

        cases = {
            "no-chat": match([step()], [step()]),
            "empty-tools": match([step([])], [step([])]),
            "noise": match([step(["read"])], [{**step(["read"]), "inputTokenEstimates": ["x"]}]),
            "different": match([step(["read"], []), step(["write"])],
                               [step(["edit"], ["read"]), step([])]),
            "changed-step": match([step(["read"]), step(["write"])],
                                  [step(["read"], ["write"]), step()]),
        }
        for outcome in ("improved", "known_difference", "regression", "error"):
            cases[outcome] = {**cases["different"], "outcome": outcome}
        before = copy.deepcopy(cases)
        self.assertEqual(run.catalog_diagnostics(cases, live=True),
                         {"available": True, "matchesWithChat": 4, "differingMatches": 2,
                          "cases": ["changed-step", "different"]})
        self.assertEqual(cases, before)
        for case in cases.values():
            del case["referenceObservations"]
        self.assertEqual(run.catalog_diagnostics(cases, live=False),
                         {"available": False, "matchesWithChat": 4, "differingMatches": None,
                          "cases": None})

    def test_capture_creates_private_profiles_under_a_group_writable_host_umask(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "mcode"
            fake.write_text(
                f"#!{sys.executable}\n"
                "import json, os, stat\n"
                "from pathlib import Path\n"
                "data = Path(os.environ['MINIMAX_DATA_DIR'])\n"
                "created = data / 'profile'\n"
                "created.write_text('fixture')\n"
                "paths = (Path.home(), data, data / 'config.yaml', Path('broken.yaml'), created)\n"
                "print(json.dumps({p.name: stat.S_IMODE(p.stat().st_mode) for p in paths}))\n")
            fake.chmod(0o700)
            result = subprocess.run(
                [sys.executable, "-B", HERE / "capture.py", fake, directory, "1", "5", "config.invalid"],
                env={"PATH": os.environ["PATH"], "HOME": directory, "TMPDIR": directory},
                umask=0o002, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            name, record = json.loads(result.stdout)
            self.assertEqual(name, "config.invalid")
            self.assertFalse(record["errors"])
            modes = json.loads(record["steps"][0]["stdout"])
            self.assertEqual(modes, {"home": 0o700, "data": 0o700, "config.yaml": 0o600,
                                     "broken.yaml": 0o600, "profile": 0o600})

    def test_correct_stdout_and_file_cannot_fake_a_provider_call(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "mcode"
            fake.write_text(
                f"#!{sys.executable}\n"
                "from pathlib import Path\n"
                f"Path('answer.txt').write_text({ANSWER!r})\n"
                f"print({ANSWER!r})\n",
                encoding="utf-8")
            fake.chmod(0o700)
            result = subprocess.run(
                [sys.executable, "-B", HERE / "run.py", "--case", "exec.text",
                 "--candidate", fake, "--report", "-"], capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            case = json.loads(result.stdout)["cases"]["exec.text"]
            self.assertEqual(case["outcome"], "regression")
            self.assertEqual([d["path"] for d in case["differences"]], ["/0/calls/0"])

    def test_real_subprocess_and_intentional_version_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "mcode"
            for version, flags, code, outcome in (
                ("0.9.4", [], 0, "improved"),
                ("0.9.4-blood.1", [], 0, "known_difference"),
                ("0.9.4-blood.1", ["--strict"], 1, "known_difference"),
                ("0.9.5", [], 1, "regression"),
            ):
                with self.subTest(version=version, flags=flags):
                    fake.write_text(f"#!{sys.executable}\nprint({version!r})\n")
                    fake.chmod(0o700)
                    result = subprocess.run(
                        [sys.executable, "-B", HERE / "run.py", "--case", "version",
                         "--candidate", fake, "--report", "-", *flags],
                        capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, code, result.stderr)
                    report = json.loads(result.stdout)
                    self.assertEqual(report["candidateSha256"], hashlib.sha256(fake.read_bytes()).hexdigest())
                    self.assertEqual(report["cases"]["version"]["outcome"], outcome)
                    self.assertEqual(report["catalogDiagnostics"],
                                     {"available": False, "matchesWithChat": 0,
                                      "differingMatches": None, "cases": None})
                    grouped = report["knownDifferencesByCategory"]["identity"]
                    names = ["version"] if outcome == "known_difference" else []
                    self.assertEqual(grouped, {"count": len(names), "cases": names})
                    self.assertEqual(len(report["notRun"]), len(ALL) - 1)
            snapshot = Path(directory) / "not-official.json"
            refused = subprocess.run([sys.executable, "-B", HERE / "run.py", "--reference", fake,
                                      "--record", snapshot], capture_output=True, timeout=10)
            self.assertEqual(refused.returncode, 2)
            self.assertFalse(snapshot.exists())


if __name__ == "__main__":
    unittest.main()
