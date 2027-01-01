"""Offline shell isolation tests. Run after blood build, optionally with --bin PATH."""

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
SECRET = "sandbox-host-unavailable-marker"


def available():
    """Probe only the kernel and Bubblewrap features. Never run model input here."""
    if not sys.platform.startswith("linux") or not Path("/usr/bin/bwrap").is_file():
        return False
    with tempfile.TemporaryDirectory(prefix="mcode-bwrap-probe-") as directory:
        fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
        try:
            result = subprocess.run([
                "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
                "--assert-userns-disabled", "--new-session", "--die-with-parent",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind-fd", str(fd), "/workspace",
                "--", "/usr/bin/true",
            ], cwd="/", env={"PATH": os.defpath}, stdin=subprocess.DEVNULL,
                pass_fds=(fd,), capture_output=True, timeout=5)
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
        finally:
            os.close(fd)


class Sandbox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.available = available()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mcode-box-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "host-home"
        self.work = self.root / "project with spaces"
        self.data = self.work / "private profile"
        self.config = self.work / "active config.json"
        for directory in [self.home, self.work, self.data, self.work / ".git", self.work / "sub", self.work / "bin"]:
            directory.mkdir(mode=0o700)
        self.outside = self.home / "outside"
        for path in [self.outside, self.work / ".env", self.work / "sub/.env.local",
                     self.work / ".git/config", self.data / "secret"]:
            path.write_text(SECRET)
        (self.work / "public").write_text("ordinary-workspace-file\n")
        (self.work / "external").symlink_to(self.outside)
        self.fake_tool = self.work / "bin/bwrap"
        self.fake_tool.write_text("#!/bin/sh\ntouch " + shlex.quote(str(self.root / "untrusted-tool")) + "\n")
        self.fake_tool.chmod(0o755)
        server = self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        server.requests = []
        server.script = []
        server.gate = None
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def invoke(self, command, *, mode="read-only", sandbox=None, permission="full", timeout_ms=3000,
               expect_error=False):
        config = {
            "defaultModel": "custom_provider:fixture/local",
            "custom_provider": {"fixture": {
                "api": CHAT, "options": {
                    "baseURL": f"http://127.0.0.1:{self.server.server_port}/v1", "apiKey": KEY,
                }, "models": {"local": {}},
            }},
        }
        if sandbox is not None:
            config["sandbox"] = sandbox
        self.config.write_text(json.dumps(config))
        call = {"name": "bash", "arguments": json.dumps({"command": command, "timeout_ms": timeout_ms})}
        tool = {"type": "function", "id": "shell", "function": call}
        initial = {"choices": [{"message": {"tool_calls": [tool]}, "finish_reason": "tool_calls"}]}
        self.server.requests.clear()
        self.server.script = [(200, initial), (200, chat("done"))]
        env = {
            "HOME": str(self.home), "MINIMAX_DATA_DIR": str(self.data),
            "LANG": "C.UTF-8", "PATH": f"{self.work / 'bin'}:{os.defpath}", "NO_COLOR": "1",
            "ALL_PROXY": "http://127.0.0.1:9", "NO_PROXY": "127.0.0.1",
            "MCODE_FAKE_SECRET": SECRET, "VIRTUAL_ENV": SECRET,
        }
        args = [str(BIN), "exec", "--config", str(self.config), "--permission", permission,
                "--timeout", "10s", "--output-format", "json"]
        if mode is not None:
            args += ["--sandbox", mode]
        args.append("Check isolation.")
        child = subprocess.run(args, cwd=self.work, env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=15)
        self.assertNotIn(KEY, child.stdout + child.stderr)
        self.assertFalse((self.root / "untrusted-tool").exists())
        if expect_error:
            self.assertNotEqual(child.returncode, 0)
            self.assertFalse(self.server.requests)
            return child.stdout + child.stderr
        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
        self.assertEqual(len(self.server.requests), 2)
        self.tools = {item["function"]["name"] for item in self.server.requests[0][2]["tools"]}
        messages = self.server.requests[-1][2]["messages"]
        replies = [m["content"] for m in messages if m["role"] == "tool"]
        self.assertEqual(len(replies), 1)
        return replies[0]

    def test_isolation_or_fail_closed(self):
        command = f"""
            printf 'cwd=%s home=%s path=%s\\n' "$PWD" "$HOME" "$PATH"
            printf '%s %s\\n' "$MCODE_FAKE_SECRET" "$VIRTUAL_ENV"
            cat public
            for file in .env sub/.env.local .git/config 'private profile/secret' 'active config.json' external {shlex.quote(str(self.outside))}; do
                cat "$file" 2>/dev/null || true
            done
            if (echo >/dev/tcp/127.0.0.1/{self.server.server_port}) 2>/dev/null; then
                echo reachable
            else
                echo offline
            fi
            touch read-only-marker
        """
        answer = self.invoke(command)
        self.assertNotIn(SECRET, answer)
        self.assertNotIn(KEY, answer)
        self.assertFalse((self.work / "read-only-marker").exists())
        self.assertIn("bash", self.tools)
        self.assertFalse(self.tools & {"write_file", "edit", "task", "task_append", "advisor", "mcp_invoke"})
        if self.available:
            self.assertIn("cwd=/workspace home=/home/mcode path=/usr/bin:/bin", answer)
            self.assertIn("ordinary-workspace-file", answer)
            self.assertIn("offline", answer)
            self.assertNotIn("reachable", answer)
        else:
            self.assertNotIn("ordinary-workspace-file", answer)
            self.assertRegex(answer.lower(), "sandbox|bwrap|bubblewrap")

    def test_writes_are_confined_and_explicit_configuration_is_respected(self):
        policy = {"enabled": True, "filesystem": {"policy": {"mode": "workspace_write"}}}
        answer = self.invoke(
            "printf 'inside' > created; printf 'outside' > external; printf 'tamper' > .env; "
            "touch .git/forbidden; touch 'private profile/forbidden'; "
            "printf 'tamper' > 'active config.json'; cat created", mode=None, sandbox=policy)
        self.assertEqual(self.outside.read_text(), SECRET)
        self.assertEqual((self.work / ".env").read_text(), SECRET)
        self.assertFalse((self.work / ".git/forbidden").exists())
        self.assertFalse((self.data / "forbidden").exists())
        self.assertEqual(json.loads(self.config.read_text())["sandbox"], policy)
        if self.available:
            self.assertIn("inside", answer)
            self.assertEqual((self.work / "created").read_text(), "inside")
        else:
            self.assertFalse((self.work / "created").exists())
            self.assertRegex(answer.lower(), "sandbox|bwrap|bubblewrap")

    def test_protected_symlinks_and_hardlinks_refuse_execution(self):
        if not self.available:
            self.skipTest("Bubblewrap unavailable. The fail-closed branch is covered separately.")
        alias = self.work / "alias"
        os.link(self.outside, alias)
        answer = self.invoke("touch ran", mode="workspace-write")
        self.assertIn("hard links", answer)
        alias.unlink()
        (self.work / ".ssh").symlink_to(self.home, target_is_directory=True)
        answer = self.invoke("touch ran", mode="workspace-write")
        self.assertIn("protected path", answer)
        self.assertFalse((self.work / "ran").exists())

    def test_timeout_stops_descendants(self):
        if not self.available:
            self.skipTest("Requires a working Bubblewrap installation")
        answer = self.invoke("(sleep 0.6 && touch late) & wait", mode="workspace-write", timeout_ms=150)
        self.assertIn("timed out", answer.lower())
        time.sleep(0.7)
        self.assertFalse((self.work / "late").exists())

    def test_mode_never_grants_shell_and_off_preserves_host_behavior(self):
        self.invoke("touch forbidden", mode="workspace-write", permission="read")
        self.assertNotIn("bash", self.tools)
        self.assertFalse((self.work / "forbidden").exists())
        answer = self.invoke("pwd; touch permitted", mode="off", sandbox={"enabled": True})
        self.assertIn(str(self.work), answer)
        self.assertTrue((self.work / "permitted").exists())

    def test_saved_filesystem_mode_requires_enabled_master_switch(self):
        for mode in ("read_only", "workspace_write"):
            for enabled in (None, False, True):
                with self.subTest(mode=mode, enabled=enabled):
                    policy = {"filesystem": {"policy": {"mode": mode}}}
                    if enabled is not None:
                        policy["enabled"] = enabled
                    answer = self.invoke("pwd", mode=None, sandbox=policy)
                    if not enabled:
                        self.assertIn(str(self.work), answer)
                    elif self.available:
                        self.assertIn("/workspace", answer)
                    else:
                        self.assertRegex(answer.lower(), "sandbox|bwrap|bubblewrap")

    def test_unrecognized_policy_stops_before_model_request(self):
        bad = {"enabled": True, "filesystem": {"policy": {"mode": "delete_guard"}}}
        self.assertIn("sandbox", self.invoke("true", mode=None, sandbox=bad, expect_error=True).lower())
        self.assertIn("sandbox", self.invoke("true", mode="invalid", expect_error=True).lower())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, add_help=False)
    parser.add_argument("--bin", type=Path, default=BIN)
    args, rest = parser.parse_known_args()
    BIN = args.bin.resolve()
    unittest.main(argv=[sys.argv[0], *rest])
