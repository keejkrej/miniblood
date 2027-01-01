"""Offline child-agent and advisor integration tests. Run after blood build."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BIN = Path(os.environ.get("MCODE_BIN", Path(__file__).resolve().parents[1] / "mcode")).resolve()
PARENT_KEY = "parent-key-synthetic"
ADVISOR_KEY = "advisor-key-synthetic"
PROMPT = "Parent history marker. Review the project."
TASK = {"description": "Review changes", "agent_name": "verifier", "prompt": "Study the patch."}


def reply(text=None, *, tool=None, args=None, finish=None):
    if tool:
        message = {"role": "assistant", "tool_calls": [
            {"type": "function", "id": f"call_{tool}", "function": {
                "name": tool, "arguments": json.dumps(args or {})}}]}
        reason = "tool_calls"
    else:
        message = {"role": "assistant", "content": text}
        reason = finish or "stop"
    return {"choices": [{"message": message, "finish_reason": reason}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3}}


def names(request):
    return {entry["function"]["name"] for entry in request.get("tools", [])}


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(data)
        self.server.paths.append(self.path)
        self.server.keys.append(self.headers.get("Authorization"))
        if not self.server.script:
            self.send_error(400)
            return
        response = self.server.script.pop(0)
        if callable(response):
            response = response()
        self.send_response(503 if "error" in response else 200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(response).encode())


class Delegation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.work = self.home / "work"
        self.work.mkdir()
        gateway = self.gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        gateway.requests, gateway.keys, gateway.script, gateway.paths = [], [], [], []
        thread = threading.Thread(target=gateway.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(gateway.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(gateway.shutdown)

        def provider(key, *models):
            return {"api": "openai-completions",
                    "options": {"baseURL": f"http://127.0.0.1:{gateway.server_port}/v1", "apiKey": key},
                    "models": {name: {} for name in models}}

        self.config = self.home / "config.json"
        self.config.write_text(json.dumps({
            "defaultModel": "custom_provider:lab/parent",
            "custom_provider": {
                "lab": provider(PARENT_KEY, "parent", "child"),
                "review": provider(ADVISOR_KEY, "critic"),
            },
        }))

    def invoke(self, script, *args, permission="smart", expect=0):
        self.gateway.script = list(script)
        self.gateway.requests.clear()
        self.gateway.keys.clear()
        self.gateway.paths.clear()
        env = {"HOME": str(self.home), "PATH": os.defpath, "LANG": "C.UTF-8", "NO_COLOR": "1",
               "NO_PROXY": "127.0.0.1", "ALL_PROXY": "http://127.0.0.1:9"}
        result = subprocess.run(
            [str(BIN), "exec", "--config", str(self.config), "--permission", permission,
             "--no-ptc", "--timeout", "10s", "--output-format", "json", *args, PROMPT],
            cwd=self.work, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            env=env, timeout=15, check=False,
        )
        self.assertNotIn(PARENT_KEY, result.stdout + result.stderr)
        self.assertNotIn(ADVISOR_KEY, result.stdout + result.stderr)
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        self.assertFalse(self.gateway.script, result.stdout + result.stderr)
        self.assertEqual(len(script), len(self.gateway.requests))
        if not expect:
            self.result = json.loads(result.stdout)
            self.assertEqual(self.result["output"], "Done")
        return self.gateway.requests

    def test_isolated_verifier(self):
        first, child, last = self.invoke([
            reply(tool="task", args={**TASK, "model": "lab/child"}),
            reply("Reviewed.\nVERDICT: PASS"),
            reply("Done"),
        ], permission="full")
        self.assertEqual([x["model"] for x in (first, child, last)], ["parent", "child", "parent"])
        self.assertIn("task", names(first))
        self.assertEqual(self.result["usage"]["inputTokens"], 20)
        self.assertEqual(self.result["usage"]["outputTokens"], 6)
        self.assertNotIn("advisor", names(first))
        self.assertFalse({"task", "advisor", "write", "edit", "bash"} & names(child))
        self.assertIn("read", names(child))
        self.assertNotIn(PROMPT, json.dumps(child))
        self.assertEqual(child["messages"][-1]["content"], TASK["prompt"])
        report = last["messages"][-1]["content"]
        for expected in ('<task_result task_id="', 'session_id="', "run_status: succeeded",
                         "model_verdict: pass", "file_change: no_observed_change", "Reviewed."):
            self.assertIn(expected, report)

    def append(self, source, content, **extra):
        def dispatch():
            message = self.gateway.requests[source]["messages"][-1]["content"]
            handle = message.partition('task_id="')[2].partition('"')[0]
            return reply(tool="task_append", args={"task_id": f" {handle} ", "content": content, **extra})
        return dispatch

    def test_append_preserves_child_context(self):
        def follow_up():
            self.config.write_text(self.config.read_text().replace("/v1", "/redirected"))
            return self.append(2, "  Clarify the risk.  ")()

        requests = self.invoke([
            reply(tool="task", args={**TASK, "model": "lab/child"}),
            reply("Initial opinion."), follow_up, reply("Risk found."),
            self.append(2, "Use original ID."), reply("Third opinion."),
            self.append(4, "Use second ID."), reply("VERDICT: PASS"),
            self.append(6, "One too many."), reply("Done"),
        ], permission="full")
        [schema] = [tool["function"]["parameters"] for tool in requests[0]["tools"]
                    if tool["function"]["name"] == "task_append"]
        self.assertEqual(set(schema["required"]), {"task_id", "content"})
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(self.gateway.paths, ["/v1/chat/completions"] * 10)
        for child in requests[1:8:2]:
            self.assertEqual(child["model"], "child")
            self.assertFalse({"task", "task_append", "advisor", "write", "edit", "bash"} & names(child))
            self.assertNotIn(PROMPT, json.dumps(child))
        self.assertEqual([msg["content"] for msg in requests[7]["messages"][1:]],
                         [TASK["prompt"], "Initial opinion.", "Clarify the risk.", "Risk found.",
                          "Use original ID.", "Third opinion.", "Use second ID."])
        reports = [r["messages"][-1]["content"] for r in requests[2:9:2]]
        self.assertEqual(len({r.split('session_id="')[1].split('"')[0] for r in reports}), 1)
        self.assertEqual(len({r.split('task_id="')[1].split('"')[0] for r in reports}), 4)
        for report in reports[1:]:
            self.assertIn('mode="activated" accepted="true"', report)
            self.assertEqual(report.split('task_id="')[1].split('"')[0], report.split('task_id="')[2].split('"')[0])
        self.assertIn("model_verdict: pass", reports[-1])
        self.assertIn("four child calls", requests[-1]["messages"][-1]["content"])

    def test_append_rejects_foreign_and_invalid_arguments(self):
        _, _, parent = self.invoke([reply(tool="task", args=TASK), reply("Private."), reply("Done")])
        old_id = parent["messages"][-1]["content"].split('task_id="')[1].split('"')[0]
        for args, code in [
            ({"task_id": old_id, "content": "Resume"}, "TASK_NOT_FOUND"),
            ({"task_id": "x", "content": " "}, "INVALID_ARGUMENT"),
            ({"task_id": " ", "content": "Next"}, "INVALID_ARGUMENT"),
            ({"task_id": "x", "content": 1}, "INVALID_ARGUMENT"),
            ({"task_id": "x", "content": "Next", "agent_name": "worker"}, "INVALID_ARGUMENT"),
            ({"task_id": '"<fake>', "content": "Next"}, "TASK_NOT_FOUND"),
        ]:
            with self.subTest(args=args):
                _, parent = self.invoke([reply(tool="task_append", args=args), reply("Done")])
                response = parent["messages"][-1]["content"]
                self.assertIn(f'code="{code}"', response)
                self.assertNotIn("Private.", response)
                self.assertNotIn("<fake>", response)

    def test_append_reserves_parent_step(self):
        _, _, _, last = self.invoke([reply(tool="task", args=TASK), reply("First."),
                                     self.append(2, "Follow up."), reply("Done")],
                                    "--max-steps", "4")
        self.assertIn("Not enough steps", last["messages"][-1]["content"])

    def test_append_retains_only_its_own_file_versions(self):
        target = self.work / "input.txt"
        target.write_text("old\nx")
        worker = reply(tool="task", args={**TASK, "agent_name": "worker"})
        read = reply(tool="read", args={"path": target.name})
        write = reply(tool="write", args={"path": target.name, "content": "new"})

        def change():
            target.write_text("old\ny")
            return self.append(3, "Edit.")()

        requests = self.invoke([
            worker, read, reply("Read."), change,
            reply(tool="edit", args={"file_path": target.name, "old_string": "old", "new_string": "new"}),
            reply("Denied."), reply("Done"),
        ])
        self.assertIn("changed since it was read", requests[5]["messages"][-1]["content"])
        self.assertEqual(target.read_text(), "old\ny")

        requests = self.invoke([
            read, worker, read, reply("Read."), worker, write, reply("Denied."),
            self.append(4, "Overwrite."), write, reply("Written."), reply("Done"),
        ])
        self.assertIn("before overwriting", requests[6]["messages"][-1]["content"])
        self.assertEqual(target.read_text(), "new")
        self.assertIn("file_change: change_observed", requests[-1]["messages"][-1]["content"])

    def test_failed_append_retires_old_handles(self):
        requests = self.invoke([
            reply(tool="task", args=TASK), reply("First."), self.append(2, "Continue."),
            reply(""), self.append(2, "Again."), reply("Done"),
        ])
        self.assertIn("run_status: failed", requests[4]["messages"][-1]["content"])
        self.assertIn("TASK_NOT_FOUND", requests[-1]["messages"][-1]["content"])

    def test_append_resets_file_observations_and_respects_read_policy(self):
        _, _, _, _, follow_up, parent = self.invoke([
            reply(tool="task", args={**TASK, "agent_name": "worker"}),
            reply(tool="write", args={"path": "result.txt", "content": "OK"}),
            reply("Written."), self.append(3, "Explain."), reply("Explained."), reply("Done"),
        ])
        self.assertIn("write", names(follow_up))
        self.assertIn("file_change: no_observed_change", parent["messages"][-1]["content"])
        _, _, _, child, after, _ = self.invoke([
            reply(tool="task", args={**TASK, "agent_name": "worker"}), reply("First."),
            self.append(2, "Try writing."), reply(tool="write", args={"path": "deny", "content": "NO"}),
            reply("Denied."), reply("Done"),
        ], permission="read")
        self.assertNotIn("write", names(child))
        self.assertIn("Error:", after["messages"][-1]["content"])
        self.assertFalse((self.work / "deny").exists())

    def test_repeated_child_calls_count_toward_parent_step_limit(self):
        # The fourth matching call stops the child before that assistant row
        # can enter replay history, but still consumes a provider step.
        (self.work / "input.txt").write_text("one")
        read = reply(tool="read", args={"path": "input.txt"})
        requests = self.invoke([
            reply(tool="task", args={**TASK, "model": "lab/child"}),
            read, read, read, read, read,
        ], "--max-steps", "6", expect=7)
        self.assertEqual([r["model"] for r in requests], ["parent", *(["child"] * 4), "parent"])
        self.assertIn("run_status: failed", requests[-1]["messages"][-1]["content"])

    def test_worker_actual_writes(self):
        task = {**TASK, "agent_name": "worker", "run_in_background": False}
        _, child, _, parent = self.invoke([
            reply(tool="task", args=task),
            reply(tool="write", args={"path": "result.txt", "content": "OK"}),
            reply("Wrote result.txt."), reply("Done"),
        ])
        self.assertIn("write", names(child))
        self.assertFalse({"task", "advisor", "bash"} & names(child))
        self.assertEqual((self.work / "result.txt").read_text(), "OK")
        report = parent["messages"][-1]["content"]
        self.assertIn("file_change: change_observed", report)
        self.assertIn(f"changed_files: {self.work / 'result.txt'}", report)

    def test_worker_inherits_read_only(self):
        _, child, parent = self.invoke([
            reply(tool="task", args={**TASK, "agent_name": "worker"}),
            reply("VERDICT: PARTIAL"), reply("Done"),
        ], permission="read")
        self.assertFalse({"write", "edit", "bash", "task", "advisor"} & names(child))
        self.assertIn("model_verdict: missing", parent["messages"][-1]["content"])

    def test_child_cannot_force_a_disallowed_write(self):
        for agent, permission in (("worker", "read"), ("explore", "full"), ("verifier", "full")):
            with self.subTest(agent=agent, permission=permission):
                _, _, after, _ = self.invoke([
                    reply(tool="task", args={**TASK, "agent_name": agent}),
                    reply(tool="write", args={"path": "denied.txt", "content": "never"}),
                    reply("Could not write."), reply("Done"),
                ], permission=permission)
                self.assertIn("Error:", after["messages"][-1]["content"])
                self.assertFalse((self.work / "denied.txt").exists())

    def test_new_config_cannot_redirect_a_child_model(self):
        def dispatch():
            self.config.write_text(self.config.read_text().replace("/v1", "/redirected"))
            return reply(tool="task", args={**TASK, "model": "lab/child"})

        _, parent = self.invoke([dispatch, reply("Done")])
        self.assertIn("unavailable", parent["messages"][-1]["content"])
        self.assertEqual(self.gateway.paths, ["/v1/chat/completions"] * 2)

    def test_task_rejections(self):
        for extra, note in [
            ({"run_in_background": True}, "task_output"),
            ({"description": "界" * 51}, "1-50"),
            ({"model_config_id": "unexpected"}, "Invalid task"),
            ({"model": "review/critic"}, "unavailable"),
            ({"effort": "  "}, "blank"),
        ]:
            with self.subTest(extra=extra):
                _, last = self.invoke([reply(tool="task", args={**TASK, **extra}), reply("Done")])
                self.assertIn(note, last["messages"][-1]["content"])

    def test_advisor_binding_isolated(self):
        def dispatch():
            # A file changed during the turn cannot switch the selected key.
            replacement = self.config.read_text().replace(ADVISOR_KEY, "replaced").replace("/v1", "/redirected")
            self.config.write_text(replacement)
            return reply(tool="advisor", args={"question": "Check \"this\"."})

        advice = reply("Check edge cases.")
        advice["usage"]["prompt_tokens_details"] = {"cached_tokens": 2, "cache_write_tokens": 3}
        first, advisor, last = self.invoke([
            dispatch, advice, reply("Done")
        ], "--advisor", "review/critic")
        self.assertIn("advisor", names(first))
        self.assertEqual(self.gateway.paths, ["/v1/chat/completions"] * 3)
        [facts] = self.result["advisor"]["calls"]
        self.assertEqual(facts["inputTokens"], 10)
        self.assertEqual(facts["cacheReadTokens"], 2)
        self.assertEqual(facts["outputTokens"], 3)
        self.assertEqual(self.result["usage"]["inputTokens"], 20)
        self.assertEqual(advisor["model"], "critic")
        self.assertFalse(advisor.get("tools"))
        self.assertEqual(self.gateway.keys, [f"Bearer {PARENT_KEY}", f"Bearer {ADVISOR_KEY}",
                                             f"Bearer {PARENT_KEY}"])
        self.assertNotIn(PARENT_KEY, json.dumps(advisor))
        self.assertNotIn(ADVISOR_KEY, json.dumps(last))
        transcript = advisor["messages"][-1]["content"]
        self.assertIn("<transcript>", transcript)
        self.assertIn(PROMPT, transcript)
        self.assertIn('</transcript>', transcript)
        self.assertIn('The agent asks: ' + json.dumps('Check "this".'), transcript)
        self.assertIn("Check edge cases.", last["messages"][-1]["content"])

    def test_advisor_one_attempt_nonfatal(self):
        _, _, parent = self.invoke([
            reply(tool="advisor"), {"error": {"message": "secret gateway detail"}},
            reply("Done"),
        ], "--advisor", "custom_provider:review/critic")
        feedback = parent["messages"][-1]["content"]
        self.assertIn("provider_error", feedback)
        self.assertNotIn("secret gateway detail", feedback)

    def test_invalid_or_off_advisor(self):
        self.invoke([], "--advisor", "review/unknown", expect=3)
        [first] = self.invoke([reply("Done")], "--advisor", "off")
        self.assertNotIn("advisor", names(first))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--bin", type=Path, default=BIN)
    options, rest = parser.parse_known_args()
    BIN = options.bin.resolve()
    unittest.main(argv=[sys.argv[0], *rest])
