"""Offline protocol tests with a synthetic provider, OAuth helper and worker."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

BINARY = Path(os.environ.get("MCODE_BIN", Path(__file__).resolve().parents[1] / "mcode")).resolve()

CURL = r"""
import json, sys
from pathlib import Path
data = sys.stdin.read()
line = next(line for line in data.splitlines() if line.startswith("data-raw = "))
body = json.loads(json.loads(line.partition(" = ")[2]))
names = [tool["name"] for tool in body.get("tools", [])]
Path("names").write_text(json.dumps(names))
if not Path("offered").exists():
    Path("offered").touch()
    content = [{"type": "tool_use", "id": "test", "name": "space_quota", "input": {}}]
    reason = "tool_use"
else:
    content = [{"type": "text", "text": "received" if "sample-quota" in json.dumps(body["messages"]) else "denied"}]
    reason = "end_turn"
print("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n" +
      json.dumps({"type": "message", "stop_reason": reason, "content": content}))
"""
WORKER = """
import json, sys
from pathlib import Path
payload = json.load(sys.stdin)
assert sys.argv[1:] == ["cn"]
assert payload["session"] and payload["name"] == "space_quota" and payload["args"] == {}
assert "fixture-only" not in json.dumps(payload)
Path("called").touch()
print(json.dumps({"content": "sample-quota", "isError": False}))
"""


class Managed(unittest.TestCase):
    def run_cli(self, flags, model="minimax/MiniMax-M3"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, script in [("curl", CURL), ("worker", WORKER), ("oauth", 'print("fixture-only")')]:
                path = root / name
                path.write_text("#!/usr/bin/python3\n" + script)
                path.chmod(0o700)
            (root / "worker.json").write_text(json.dumps([{
                "type": "function", "function": {"name": "space_quota", "description": "Check quota",
                                                  "parameters": {"type": "object", "properties": {}}}}]))
            env = dict(PATH=f"{root}:/usr/bin:/bin", HOME=tmp, MAVIS_REGION="cn",
                       MINIBLOOD_MANAGED_TOOLS=str(root / "worker"), MINIBLOOD_OAUTH_HELPER=str(root / "oauth"),
                       MINIMAX_API_KEY="fixture-only")
            profile = root / ".minimax"
            profile.mkdir(mode=0o700)
            (profile / "config.yaml").write_text("minimaxModelSource: token_plan\n")
            result = subprocess.run([BINARY, "exec", "--model", model, *flags, "check"], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            return ("space_quota" in json.loads((root / "names").read_text()),
                    (root / "called").exists(), result.stdout.strip())

    def test_round_trip(self):
        self.assertEqual(self.run_cli(["--permission", "full"]), (True, True, "received"))

    def test_non_interactive_restrictions_and_byok(self):
        for flags, model in [([], "minimax/MiniMax-M3"), (["--permission", "read"], "minimax/MiniMax-M3"),
                             (["--permission", "full"], "minimax_api/MiniMax-M3")]:
            with self.subTest(flags=flags, model=model):
                self.assertEqual(self.run_cli(flags, model), (False, False, "denied"))
