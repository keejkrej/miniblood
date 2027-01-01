"""Exercise local Skills through the native CLI and a loopback model."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

sys.dont_write_bytecode = True
from workflows.model import Model


BIN = Path(os.environ.get("MCODE_BIN", Path(__file__).resolve().parents[1] / "mcode")).resolve()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def skill(directory, name, description, body):
    return write(directory / name / "SKILL.md", f"---\nname: {name}\ndescription: {description}\n---\n{body}\n")


def tools(request):
    return {entry["function"]["name"]: entry["function"] for entry in request.get("tools", [])}


def user_texts(request):
    for message in request["messages"]:
        if message["role"] != "user":
            continue
        content = message["content"]
        if isinstance(content, str):
            yield content
        else:
            yield "".join(part["text"] for part in content if part["type"] == "text")


class Skills(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mcode-skills-")
        self.addCleanup(tmp.cleanup)
        home = self.home = Path(tmp.name).resolve()
        self.workspace = home / "work #雪"
        self.data = home / "profile"
        self.root = self.workspace / ".agents" / "skills"
        self.root.mkdir(parents=True)
        self.data.mkdir(mode=0o700)
        self.model = Model(managed=True)
        self.addCleanup(self.model.close)
        write(self.data / "config.yaml", self.model.config()).chmod(0o600)
        node = shutil.which("node")
        self.env = {
            "PATH": (str(Path(node).parent) + os.pathsep if node else "") + os.defpath,
            "LANG": "C.UTF-8",
            "HOME": str(home),
            "MINIMAX_DATA_DIR": str(self.data),
            "MAVIS_DATA_DIR": str(self.data),
            "MCODE_OFFLINE": "1",
            "MCODE_DISABLE_TELEMETRY": "1",
            "DO_NOT_TRACK": "1",
            "TMPDIR": str(home),
            "ALL_PROXY": self.model.origin,
            "NO_PROXY": "127.0.0.1",
            "NO_COLOR": "1",
        }

    def invoke(self, prompt, *extra, request_skill=None, before_load=None):
        requests = []

        def script(request):
            requests.append(request)
            if request_skill and len(requests) == 1:
                if before_load:
                    before_load()
                return {
                    "type": "function",
                    "id": "load-file",
                    "function": {"name": "skill", "arguments": json.dumps({"name": request_skill})},
                }
            return "checked"

        self.model.script = script
        with self.model.invocation():
            result = subprocess.run(
                [BIN, "exec", "--cwd", self.workspace, "--output-format", "json", "--permission", "smart",
                 "--no-ptc", "--timeout", "15s", *extra, prompt],
                cwd=self.home, env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(json.loads(result.stdout)["output"], "checked")
        self.assertEqual(len(requests), 2 if request_skill else 1)
        return requests

    def test_only_the_selected_body_reaches_the_model(self):
        skill(self.root, "format-notes", "Shadowed description", "SHADOWED_BODY")
        source = skill(self.workspace / ".minimax" / "skills", "format-notes", "Format meeting notes",
                       "BODY_ON_DEMAND {{DATA_DIR}}/$ARGUMENTS")
        skill(self.data / "skills", "profile-example", "Profile skill", "UNSELECTED_BODY")
        first, second = self.invoke("Format my notes", request_skill="format-notes")
        definition = tools(first)["skill"]
        self.assertEqual(definition["parameters"]["required"], ["name"])
        self.assertEqual(definition["parameters"]["properties"]["name"]["type"], "string")
        # Upstream budgets descriptions and can list a skill by name only.
        self.assertIn("format-notes", json.dumps(first))
        self.assertIn("profile-example", json.dumps(first))
        self.assertNotIn("BODY_ON_DEMAND", json.dumps(first))
        self.assertNotIn("Shadowed description", json.dumps(first))
        self.assertNotIn("SHADOWED_BODY", json.dumps(second))
        self.assertNotIn("UNSELECTED_BODY", json.dumps(second))
        # The reference appends a time-remaining reminder after a tool call.
        response, = [message for message in second["messages"] if message["role"] == "tool"]
        self.assertEqual(response["tool_call_id"], "load-file")
        path = quote(str(source), safe="!$&'()*+,-./:;=@_").replace("~", "%7E")
        body = source.read_text(encoding="utf-8").replace("{{DATA_DIR}}", str(self.data))
        self.assertEqual(response["content"], f"# Skill: format-notes\nLocation: files://{path}\n\n{body}")

    def test_explicit_external_priority(self):
        config = self.model.config() + "\nskills:\n  external:\n    sources:\n      workspace-agents: {priority: 90}\n"
        write(self.data / "config.yaml", config)
        skill(self.root, "analyze-notes", "Agents copy", "AGENTS_PRIORITY")
        for directory in (".claude", ".minimax"):
            skill(self.workspace / directory / "skills", "analyze-notes", "Other copy", "LOWER_PRIORITY")
        first, second = self.invoke("Analyze my notes", request_skill="analyze-notes")
        self.assertIn("analyze-notes", json.dumps(first))
        self.assertNotIn("AGENTS_PRIORITY", json.dumps(first))
        self.assertNotIn("LOWER_PRIORITY", json.dumps(second))
        response, = [message for message in second["messages"] if message["role"] == "tool"]
        self.assertIn("AGENTS_PRIORITY", response["content"])

    def test_disable_external_keeps_profile_skills(self):
        write(self.data / "config.yaml", self.model.config() + "\nskills: {external: {enabled: false}}\n")
        skill(self.home / ".claude" / "skills", "from-home", "Home copy", "HOME_COPY")
        skill(self.root, "from-project", "Project copy", "PROJECT_COPY")
        skill(self.data / "skills", "from-profile", "Profile copy", "PROFILE_COPY")
        first, second = self.invoke("Check one source", request_skill="from-profile")
        self.assertIn("from-profile", json.dumps(first))
        self.assertNotIn("from-home", json.dumps(first))
        self.assertNotIn("from-project", json.dumps(first))
        self.assertNotIn("PROFILE_COPY", json.dumps(first))
        response, = [message for message in second["messages"] if message["role"] == "tool"]
        self.assertIn("PROFILE_COPY", response["content"])

    def test_relative_profile_stays_relative_to_the_launcher(self):
        self.env.update(MINIMAX_DATA_DIR="profile", MAVIS_DATA_DIR="profile")
        skill(self.data / "skills", "launch-local", "Selected profile", "EXPECTED_PROFILE")
        skill(self.workspace / "profile" / "skills", "launch-local", "Wrong profile", "WORKSPACE_COPY")
        first, second = self.invoke("Which profile?", request_skill="launch-local")
        self.assertIn("Selected profile", tools(first)["skill"]["description"])
        self.assertNotIn("WORKSPACE_COPY", json.dumps(second))
        response, = [message for message in second["messages"] if message["role"] == "tool"]
        self.assertIn("EXPECTED_PROFILE", response["content"])

    def test_plugin_slash_invocation_is_reference_only(self):
        package = self.workspace / "local-plugin"
        manifest = {"schemaVersion": 1, "name": "notes", "skills": ["skills/outline/SKILL.md"],
                    "hooks": ["hooks/hooks.json"]}
        write(package / ".minimax-plugin" / "plugin.json", json.dumps(manifest))
        marker = self.workspace / "hook-ran"
        hook = {"type": "command", "command": f'touch "{marker}"'}
        write(package / "hooks" / "hooks.json", json.dumps({"hooks": {"Stop": [{"hooks": [hook]}]}}))
        skill(package / "skills", "outline", "Outline a topic", f'OUTLINE $ARGUMENTS\n!\x60touch "{marker}"\x60')
        skill(package / "skills", "private", "Unlisted file", "NOT_REGISTERED")
        request, = self.invoke("/notes:outline café", "--plugin", "local-plugin")
        self.assertIn("notes:outline", tools(request)["skill"]["description"])
        self.assertNotIn("Unlisted file", json.dumps(request))
        self.assertEqual(request["messages"][-1]["role"], "user")
        self.assertIn("OUTLINE café", request["messages"][-1]["content"])
        self.assertFalse(marker.exists())

    def test_catalog_is_absent_in_lightweight_mode(self):
        skill(self.root, "local-task", "A test description", "LOCAL_BODY")
        request, = self.invoke("/local-task args", "--mode", "lightweight")
        self.assertNotIn("skill", tools(request))
        self.assertNotIn("LOCAL_BODY", json.dumps(request))
        self.assertNotIn("<preloaded-skill", json.dumps(request))
        self.assertTrue(any(text.endswith("/local-task args") for text in user_texts(request)))

    @unittest.skipUnless(os.name == "posix", "uses filesystem links and a FIFO")
    def test_non_regular_files_and_replacement_after_discovery_are_refused(self):
        target = skill(self.root, "active", "Currently available", "Initial content")
        external = skill(self.home / "outside", "other", "Forbidden description", "FORBIDDEN_MARKER")
        (self.root / "folder-link").symlink_to(external.parent, target_is_directory=True)
        for directory in ("named-pipe", "file-link", "huge", "hardlink"):
            (self.root / directory).mkdir()
        os.mkfifo(self.root / "named-pipe" / "SKILL.md")
        (self.root / "file-link" / "SKILL.md").symlink_to(external)
        os.link(external, self.root / "hardlink" / "SKILL.md")
        with (self.root / "huge" / "SKILL.md").open("wb") as file:
            file.truncate(2**31)

        def replace_file():
            target.unlink()
            target.symlink_to(external)

        first, second = self.invoke("Check one skill", request_skill="active", before_load=replace_file)
        self.assertIn("Currently available", tools(first)["skill"]["description"])
        self.assertNotIn("Forbidden description", json.dumps(first))
        self.assertNotIn("FORBIDDEN_MARKER", json.dumps(second))
        self.assertIn("unavailable", second["messages"][-1]["content"])


if __name__ == "__main__":
    unittest.main()
