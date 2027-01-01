"""Mutation tests for the programmatic tool calling oracle. No VM or npm needed."""

import copy
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from check import HERE, compare, main, snapshot
from probe import call, history, observation


class Contract(unittest.TestCase):
    def setUp(self):
        self.reference = snapshot(HERE / "reference.json")
        self.rules = json.loads((HERE / "differences.json").read_text(encoding="utf-8"))

    def test_exact_or_declared_alternative_only(self):
        ref = self.reference
        self.assertEqual(compare(ref, ref, self.rules, strict=True)["exitCode"], 0)
        allowed = {**ref, **{key: rule["native"] for key, rule in self.rules.items()}}
        result = compare(ref, allowed, self.rules)
        self.assertEqual(result["summary"]["known_difference"], len(self.rules))
        self.assertEqual(result["exitCode"], 0)
        self.assertEqual(compare(ref, allowed, self.rules, strict=True)["exitCode"], 1)
        unsafe = {**allowed, "catalog.guest": [*allowed["catalog.guest"], "write"]}
        self.assertEqual(compare(ref, unsafe, self.rules)["exitCode"], 1)

    def test_semantic_drift_is_detected(self):
        for name, path, value in (
            ("read.grep", (0, "data", "totalLines"), 2),
            ("read.grep", (0, "isError"), 0),  # JSON booleans matter.
            ("read.grep", (1, "data", "matches", 0, "line"), 1),
            ("page", (0, "truncation", "nextOffset"), 1),
            ("search", (1, "counts", 0, "count"), 0),
            ("globals", (3,), False),
            ("console", ("prefix",), ""),
            ("failed.read", ("value", "error", "code"), "PTC_TOOL_ERROR"),
            ("result", ("status",), "failed"),
            ("result", ("usage", "totalTokens"), 0),
        ):
            with self.subTest(name=name, path=path):
                data = copy.deepcopy(self.reference)
                target = data[name]
                for part in path[:-1]:
                    target = target[part]
                target[path[-1]] = value
                result = compare(self.reference, data, self.rules)
                self.assertEqual(result["exitCode"], 1)
                self.assertEqual(result["observations"][name]["outcome"], "regression")

    def test_native_error_text_and_status_cannot_be_substituted(self):
        native = {**self.reference, **{k: v["native"] for k, v in self.rules.items()}}
        for key in ("thrown", "missing.tool", "syntax"):
            altered = {**native, key: '<ptc_error code="guest_error">unknown</ptc_error>'}
            self.assertEqual(compare(self.reference, altered, self.rules)["exitCode"], 1)
        changed = copy.deepcopy(native)
        changed["failed.read"]["error"]["code"] = "PTC_TOOL_ERROR"
        self.assertEqual(compare(self.reference, changed, self.rules)["exitCode"], 1)

    def test_tool_history_pairs_id_and_arguments(self):
        request = {"role": "assistant", "tool_calls": [call("console")]}
        reply = {"role": "tool", "tool_call_id": "ptc-console", "content": "ok"}
        self.assertEqual(history([request, reply]), {"console": "ok"})
        changed = copy.deepcopy(request)
        changed["tool_calls"][0]["function"]["arguments"] = '{"code":"return 1"}'
        for messages in ([request], [request, {**reply, "tool_call_id": "wrong"}],
                         [changed, reply], [request, {"role": "user"}, reply],
                         [reply, request], [request, reply, reply]):
            with self.assertRaises(ValueError):
                history(messages)

    def test_unstable_ids_remain_correlated(self):
        child_id = "3b22b4cc-8340-4d35-ae66-be16426dd391"
        work = Path("/example/project")
        raw = self.reference["failed.read"]
        text = raw["prefix"] + "\n" + json.dumps(raw["value"])
        text = text.replace("<child-id>", child_id).replace("<workspace>", str(work))
        self.assertEqual(observation("failed.read", text, work), raw)
        self.assertNotEqual(observation("failed.read", text.replace(child_id, "wrong", 1), work),
                            raw)

    def test_stale_fixture_and_tampered_capture(self):
        saved = json.loads((HERE / "reference.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as path:
            target = Path(path) / "copy.json"
            for group, key in (("metadata", "probeSha256"), ("observations", "syntax")):
                changed = copy.deepcopy(saved)
                changed[group][key] = "unreviewed"
                target.write_text(json.dumps(changed), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "unapproved"):
                    snapshot(target)

    def test_native_candidate_requires_explicit_trust(self):
        argv = ["check.py", "--candidate", sys.executable, "--worker", sys.executable]
        with patch.object(sys, "argv", argv), redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as failure:
                main()
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("--trusted-native", stderr.getvalue())

    def test_capture_error_replaces_any_old_report(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.json"
            report.write_text('{"exitCode":0}', encoding="utf-8")
            binary = str(Path(sys.executable).resolve())
            argv = ["check.py", "--candidate", binary, "--worker", binary,
                    "--trusted-native", "--report", str(report)]
            with patch.object(sys, "argv", argv), redirect_stderr(io.StringIO()), \
                    patch("check.observe", side_effect=ValueError("test isolation failure")):
                self.assertEqual(main(), 2)
            actual = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(actual, {"exitCode": 2, "error": "test isolation failure"})


if __name__ == "__main__":
    unittest.main()
