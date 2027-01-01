"""Offline CLI tests for trusted user hooks. Run after blood build."""

import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

if __package__:
    from .test_providers import CHAT, KEY, Fixture, chat
else:
    from test_providers import CHAT, KEY, Fixture, chat


BIN = Path(__file__).resolve().parents[1] / "mcode"
PROMPT = "Read the workspace. $(touch never-execute)"
NOTICE = "private-ui-notice"
PRIVATE = "private-control-diagnostic"


def group(command, matcher="*", **options):
    return [{"matcher": matcher, "hooks": [{"type": "command", "command": command, **options}]}]


def emit(doc):
    return "printf '%s\\n' " + shlex.quote(json.dumps(doc))


def tool(name, args):
    call = {"id": "test-call", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
    return {"choices": [{"message": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}


def write(path="denied.txt", content="bad"):
    return tool("write", {"path": path, "content": content})


class HookFixture(Fixture):
    def respond(self, request):
        # The model request has arrived. Hold back the reply until the
        # workspace replacement finishes, without a timing-dependent sleep.
        operation = getattr(self.server, "before_reply", None)
        if operation:
            self.server.before_reply = None
            operation()
        super().respond(request)


class Hooks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mcode-hook-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.data = self.home / ".minimax"
        self.home.mkdir(mode=0o700)
        self.data.mkdir(mode=0o700)
        self.work.mkdir(mode=0o700)
        self.file = self.data / "hooks.json"
        server = self.server = ThreadingHTTPServer(("127.0.0.1", 0), HookFixture)
        server.gate = None
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "defaultModel": "custom_provider:fixture/local",
            "custom_provider": {"fixture": {
                "api": CHAT, "models": {"local": {}},
                "options": {"baseURL": f"http://127.0.0.1:{server.server_port}/v1", "apiKey": KEY},
            }},
        }))
        self.config.chmod(0o600)

    def configure(self, *, enabled=True, **events):
        self.file.write_text(json.dumps({"enabled": enabled, "hooks": events}))
        self.file.chmod(0o600)

    def invoke(self, *replies, data=None, permission="smart", expect_failure=False, options=()):
        self.server.requests = []
        self.server.script = [(200, reply) for reply in replies]
        env = {
            "HOME": str(self.home), "PATH": os.defpath, "LANG": "C.UTF-8", "NO_COLOR": "1",
            "NO_PROXY": "127.0.0.1", "ALL_PROXY": "http://127.0.0.1:9",
            "CUSTOM_TEST_SECRET": KEY, "OPENAI_API_KEY": KEY, "ANTHROPIC_API_KEY": KEY,
            "BASH_ENV": str(self.work / "untrusted-init"),
        }
        if data:
            env["MINIMAX_DATA_DIR"] = str(data)
        command = [str(BIN), "exec", "--config", str(self.config), "--permission", permission,
                   "--timeout", "8s", "--output-format", "json", *options, PROMPT]
        proc = subprocess.run(command, cwd=self.work, stdin=subprocess.DEVNULL, env=env,
                              capture_output=True, text=True, timeout=12, check=False)
        self.assertNotIn(KEY, proc.stdout + proc.stderr)
        self.assertNotIn(NOTICE, proc.stdout + proc.stderr)
        self.assertNotIn(PRIVATE, proc.stdout + proc.stderr)
        self.assertFalse(self.server.script, proc)
        self.assertEqual(len(replies), len(self.server.requests), proc)
        self.assertEqual(proc.returncode != 0, expect_failure, proc)
        self.assertFalse((self.work / "never-execute").exists())
        self.bodies = [r[2] for r in self.server.requests]
        self.assertNotIn(NOTICE, json.dumps(self.bodies))
        self.assertNotIn(PRIVATE, json.dumps(self.bodies))
        self.assertNotIn(KEY, json.dumps(self.bodies))
        return json.loads(proc.stdout)

    def test_user_guards_can_block_before_the_first_request(self):
        for command in ["echo rejected >&2; exit 2", emit({"decision": "block", "reason": "rejected"})]:
            with self.subTest(command=command):
                self.configure(UserPromptSubmit=group(command))
                result = self.invoke(expect_failure=True)
                self.assertIn("rejected", json.dumps(result["error"]))

    def test_event_data_context_and_display_channel_are_separate(self):
        self.configure(
            SessionStart=group("env >hook-env; cat >start; echo startup-guidance"),
            UserPromptSubmit=group("cat >prompt; " + emit({
                "systemMessage": NOTICE,
                "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "prompt-guidance"},
            })),
            PostToolUse=group("cat >post; " + emit({"additionalContext": "after-reading"}), "glob|read"),
        )
        (self.work / "untrusted-init").write_text("touch never-execute\n")
        (self.work / "target.txt").write_text("sample content")
        self.invoke(tool("read", {"path": "target.txt"}), chat("done"))
        env = (self.work / "hook-env").read_text()
        self.assertNotIn(KEY, env)
        self.assertNotIn("BASH_ENV=", env)
        self.assertIn("MINIMAX_PROJECT_DIR=" + str(self.work), env)
        self.assertIn("MINIMAX_HOOKS_DIR=" + str(self.data), env)
        first = json.dumps(self.bodies[0]["messages"])
        self.assertIn("startup-guidance", first)
        self.assertIn("prompt-guidance", first)
        self.assertIn("after-reading", json.dumps(self.bodies[1]["messages"]))
        for file, event in [("start", "SessionStart"), ("prompt", "UserPromptSubmit"), ("post", "PostToolUse")]:
            payload = json.loads((self.work / file).read_text())
            self.assertEqual(payload["hook_event_name"], event)
            self.assertEqual(payload["cwd"], str(self.work))
            self.assertTrue(payload["session_id"])
            self.assertNotIn(KEY, json.dumps(payload))
        self.assertEqual(json.loads((self.work / "prompt").read_text())["prompt"], PROMPT)
        self.assertEqual(payload["tool_name"], "read")
        self.assertEqual(payload["tool_input"], {"path": "target.txt"})
        self.assertIn("sample content", json.dumps(payload["tool_response"]))
        for path in self.home.rglob("*"):
            if path != self.file and path.is_file():
                self.assertNotIn(NOTICE.encode(), path.read_bytes(), str(path))

    def test_tool_veto_blocks_write_and_disables_nested_execution(self):
        deny = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": "guard-rejected"}}
        self.configure(PreToolUse=group("cat >pre; " + emit(deny), "edit, write"))
        self.invoke(write(), chat("done"))
        self.assertFalse((self.work / "denied.txt").exists())
        self.assertEqual(json.loads((self.work / "pre").read_text())["tool_use_id"], "test-call")
        self.assertIn("guard-rejected", json.dumps(self.bodies[1]["messages"]))
        names = {t["function"]["name"] for t in self.bodies[0]["tools"]}
        self.assertIn("write", names)
        self.assertFalse(names & {"task", "task_append", "agent", "code_execution", "execute_code", "ptc"})

    def test_rewrites_and_grants_are_ignored(self):
        change = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                         "updatedInput": {"path": "rewritten", "content": "changed"}}}
        self.configure(PreToolUse=group(emit(change), "write"))
        self.invoke(write("direct", "original"), chat("done"))
        self.assertEqual((self.work / "direct").read_text(), "original")
        self.assertFalse((self.work / "rewritten").exists())
        self.invoke(write(), chat("done"), permission="read")
        self.assertFalse((self.work / "denied.txt").exists())

    def test_feedback_allows_at_most_one_extra_answer(self):
        self.configure(Stop=group("cat >>stops; " + emit({"decision": "block", "reason": "please-review"})))
        result = self.invoke(chat("draft"), chat("final"))
        self.assertEqual(result["output"], "final")
        self.assertIn("please-review", json.dumps(self.bodies[1]["messages"]))
        first = json.loads((self.work / "stops").read_text().splitlines()[0])
        self.assertEqual(first["last_assistant_message"], "draft")

    def test_untrusted_or_disabled_hooks_are_inert(self):
        hooks = group("touch never-execute")
        self.configure(enabled=False, UserPromptSubmit=hooks)
        self.invoke(chat("done"))
        self.configure(UserPromptSubmit=group("touch never-execute", enabled=False))
        self.invoke(chat("done"))
        self.configure(UserPromptSubmit=hooks)
        self.file.chmod(0o666)
        self.invoke(chat("done"))
        self.file.chmod(0o600)
        self.data.chmod(0o777)
        # invoke also verifies the hook was ignored. The same directory is
        # unsafe for saving the session, so publication must be refused.
        result = self.invoke(chat("done"), expect_failure=True)
        self.assertEqual(result["error"]["code"], "SESSION_SAVE_FAILED")
        self.data.chmod(0o700)
        source = self.work / "hooks.json"
        self.file.rename(source)
        self.file.symlink_to(source)
        self.invoke(chat("done"))
        self.file.unlink()
        os.link(source, self.file)
        self.invoke(chat("done"))
        self.file.unlink()
        project = self.work / "my-profile"
        project.mkdir(mode=0o700)
        source.rename(project / "hooks.json")
        self.invoke(chat("done"), data=project)
        self.invoke(write("my-profile/hooks.json", "replacement"), chat("done"), data=project)
        self.assertIn("never-execute", (project / "hooks.json").read_text())

    def test_guard_diagnostics_are_bounded_and_do_not_leak_stderr(self):
        for command in ["echo private-error >&2; exit 1", "echo '{private-error'",
                        "head -c 70000 /dev/zero", "head -c 70000 /dev/zero >&2"]:
            with self.subTest(command=command):
                self.configure(UserPromptSubmit=group(command))
                result = self.invoke(expect_failure=True)
                self.assertIn("blocked", json.dumps(result["error"]).lower())
                self.assertNotIn("private-error", json.dumps(result))

    def test_invalid_controls_block_prompt_and_tool_without_disclosing_diagnostics(self):
        for decision in [{"continue": "false"}, {"decision": False}, {"decision": "invalid"},
                         {"hookSpecificOutput": {"permissionDecision": "invalid"}}]:
            command = "echo " + PRIVATE + " >&2; " + emit({
                "reason": PRIVATE, "systemMessage": NOTICE, "additionalContext": PRIVATE, **decision,
            })
            with self.subTest(event="UserPromptSubmit", decision=decision):
                self.configure(UserPromptSubmit=group(command))
                result = self.invoke(expect_failure=True)
                self.assertIn("invalid decision", json.dumps(result["error"]))
            with self.subTest(event="PreToolUse", decision=decision):
                self.configure(PreToolUse=group(command, "write"))
                self.invoke(write(), chat("done"))
                self.assertIn("invalid decision", json.dumps(self.bodies[1]["messages"]))
                self.assertFalse((self.work / "denied.txt").exists())

    def test_malformed_group_invalidates_every_registration(self):
        for event, malformed in [("PreToolUse", {}), ("PreToolUse", [{}]),
                                 ("UnknownEvent", [{"hooks": False}]), ("Stop", [None])]:
            with self.subTest(event=event, malformed=malformed):
                self.configure(UserPromptSubmit=group("touch never-execute"), **{event: malformed})
                self.invoke(chat("done"))

    def test_explicit_synchronous_guard_still_vetoes_writes(self):
        guard = group("echo explicit-veto >&2; exit 2", "write", **{"async": False})
        self.configure(PreToolUse=guard)
        self.invoke(write(), chat("done"))
        self.assertIn("explicit-veto", json.dumps(self.bodies[1]["messages"]))
        self.assertFalse((self.work / "denied.txt").exists())

    def test_matcher_and_async_registration_validation(self):
        omitted = group("echo omitted >>log")[0]
        del omitted["matcher"]
        groups = [omitted, *group("echo wildcard >>log"), *group("echo empty >>log", ""),
                  *group("echo spaces >>log", "   "), *group("echo rewake >>log", asyncRewake=True),
                  *group("echo async >>log", **{"async": True}),
                  *group("echo invalid >>log", **{"async": "false"})]
        self.configure(PreToolUse=groups)
        self.invoke(write("allowed.txt", "ok"), chat("done"))
        self.assertEqual((self.work / "log").read_text().splitlines(), ["omitted", "wildcard"])
        self.assertEqual((self.work / "allowed.txt").read_text(), "ok")

    def test_hook_launch_rechecks_workspace_when_model_is_delayed(self):
        original = self.root / "original"

        def replace_workspace():
            self.work.rename(original)
            self.work.mkdir(mode=0o700)

        self.configure(
            UserPromptSubmit=group("touch prompt-ran"),
            PreToolUse=group("touch unexpected-handler", "write"),
            Stop=group("touch unexpected-stop"),
        )
        self.server.before_reply = replace_workspace
        self.invoke(write(), chat("done"))
        self.assertTrue((original / "prompt-ran").exists())
        self.assertIn("verify the original workspace", json.dumps(self.bodies[1]["messages"]))
        for directory in [original, self.work]:
            for path in ["unexpected-handler", "unexpected-stop", "denied.txt"]:
                self.assertFalse((directory / path).exists(), (directory, path))

    def test_timeout_cleans_up_process_group(self):
        self.configure(UserPromptSubmit=group("(sleep 1.4; touch orphan) & wait", timeout=1))
        start = time.monotonic()
        result = self.invoke(expect_failure=True)
        self.assertIn("timed out", json.dumps(result["error"]).lower())
        self.assertLess(time.monotonic() - start, 4)
        time.sleep(0.6)
        self.assertFalse((self.work / "orphan").exists())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, add_help=False)
    parser.add_argument("--bin", type=Path, default=BIN)
    args, rest = parser.parse_known_args()
    BIN = args.bin.resolve()
    unittest.main(argv=[sys.argv[0], *rest])
