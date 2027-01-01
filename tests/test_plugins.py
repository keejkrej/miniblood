"""Exercise local plugin contracts with disposable profiles and no real credentials."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
from workflows.model import Model


BIN = Path(os.environ.get("MCODE_BIN", Path(__file__).resolve().parents[1] / "mcode")).resolve()


def private_directory(path):
    # mkdir(parents=True) applies its mode only to the last component.
    # Keep the caller's umask intact so the actual CLI inherits it.
    if not path.exists():
        private_directory(path.parent)
        path.mkdir(mode=0o700)


def write(path, content):
    private_directory(path.parent)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o600)
    return path


def package(path, name="demo", description="Demo"):
    manifest = {
        "schemaVersion": 1, "name": name, "version": "1.0.0", "description": description,
        "author": "Local Author", "icon": "icon.png", "category": "Other", "exampleQueries": [],
        "apps": [], "mcpServers": [], "skills": ["skills/research/SKILL.md"],
    }
    write(path / ".minimax-plugin/plugin.json", json.dumps(manifest))
    write(path / "icon.png", "icon")
    write(path / "skills/research/SKILL.md", "---\nname: research\ndescription: Check sources\n---\nLOCAL_BODY\n")
    return path


def summary(name="demo", description="Demo", enabled=True):
    return {
        "pluginId": name + "@local", "name": name, "displayName": name, "marketplaceName": "local",
        "version": "1.0.0", "description": description, "author": "Local Author",
        "installed": True, "enabled": enabled,
        "capabilities": {"appCount": 0, "mcpServerCount": 0, "skillCount": 1},
    }


class Plugins(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mcode-plugins-")
        self.addCleanup(tmp.cleanup)
        home = self.home = Path(tmp.name).resolve()
        self.workspace = home / "workspace"
        self.data = home / "profile"
        self.workspace.mkdir(mode=0o700)
        self.data.mkdir(mode=0o700)
        self.root = self.data / "plugins"
        self.state = self.data / "mcode-plugins.json"
        node = shutil.which("node")
        self.env = {
            "PATH": (str(Path(node).parent) + os.pathsep if node else "") + os.defpath,
            "LANG": "C.UTF-8", "HOME": str(home), "MINIMAX_DATA_DIR": str(self.data),
            "MAVIS_DATA_DIR": str(self.data), "TMPDIR": str(home), "MCODE_OFFLINE": "1",
            "MCODE_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1", "NO_COLOR": "1",
        }

    def invoke(self, *args, error=False, env=None, stdin=None):
        result = subprocess.run(
            [BIN, *args], env=self.env if env is None else env, cwd=self.workspace,
            input=stdin, stdin=subprocess.DEVNULL if stdin is None else None, capture_output=True,
            text=True, timeout=60,
        )
        if error:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertEqual(result.stdout, "")
            return result.stderr
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        return result.stdout

    def plugin(self, *args, **kw):
        return self.invoke("plugin", *args, **kw)

    def listed(self, *args):
        return json.loads(self.plugin("list", *args, "--json"))

    # These four tests run unmodified against published MiniMax Code 0.9.4.
    def test_list_local(self):
        package(self.root / "z-last", "demo")
        package(self.root / "a-first", "other", "Other")
        expected = {"installed": [summary(), summary("other", "Other")], "available": []}
        self.assertEqual(self.listed("-m", "local", "--available"), expected)
        self.assertEqual(self.plugin("list", "--marketplace", "local").splitlines(),
                         ["[*] demo@local\tenabled", "[*] other@local\tenabled"])

    def test_toggle_local(self):
        package(self.root / "directory-name")
        self.assertEqual(json.loads(self.plugin("disable", "DEMO@local", "--json")), summary(enabled=False))
        self.assertEqual(self.plugin("list", "-m", "local").splitlines(), ["[-] demo@local\tdisabled"])
        self.assertEqual(self.plugin("enable", "demo").splitlines(), ["[*] demo@local\tenabled"])
        self.assertEqual(self.listed("--marketplace", "local"), {"installed": [summary()], "available": []})

    def test_unknown_local_selector(self):
        self.assertIn("Plugin not found: missing@local", self.plugin("disable", "missing@local", "--json", error=True))

    def test_compatible_display_metadata(self):
        examples = [
            ("extra", ".codex-plugin", "Codex example", "A. Author", "extra"),
            ("tools", ".claude-plugin", "Claude example", "B. Author", "Tool box"),
        ]
        expected = []
        for name, kind, description, author, display in examples:
            path = self.root / name
            manifest = {
                "name": name, "version": "1.0.0", "description": description,
                "author": {"name": author}, "interface": {"displayName": "Ignored nested title"},
            }
            if display != name:
                manifest["displayName"] = display
            write(path / kind / "plugin.json", json.dumps(manifest))
            write(path / "skills/research/SKILL.md",
                  "---\nname: research\ndescription: Check sources\n---\nUnlisted body\n")
            expected.append({**summary(name, description), "displayName": display, "author": author})
        self.assertEqual(self.listed("-m", "local"), {"installed": expected, "available": []})

    def test_one_private_profile_and_stable_root_identity(self):
        folder = package(self.root / "folder")
        package(self.root / "second", "other", "Other")
        self.assertEqual(len(self.listed()["installed"]), 2)
        self.assertFalse(self.state.exists())
        self.plugin("disable", "demo")
        self.plugin("disable", "demo@local")
        self.plugin("disable", "other")
        self.assertEqual(json.loads(self.state.read_text())["disabledRoots"], [str(folder), str(self.root / "second")])
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.data / "mcode-plugins.lock").stat().st_mode), 0o600)
        self.assertFalse(list(self.data.glob(".mcode-plugins-*.tmp")))
        package(folder, "renamed")
        self.assertEqual([x["enabled"] for x in self.listed()["installed"]], [False, False])
        self.plugin("enable", "other")
        self.assertEqual(json.loads(self.state.read_text())["disabledRoots"], [str(folder)])
        second = self.home / ".minimax-work"
        package(second / "plugins" / "folder", "renamed")
        env = {k: v for k, v in self.env.items() if k not in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR")}
        other = self.invoke("--profile", "work", "plugin", "list", "--json", env=env)
        self.assertTrue(json.loads(other)["installed"][0]["enabled"])
        self.assertFalse(self.listed()["installed"][1]["enabled"])
        self.assertFalse((second / "mcode-plugins.json").exists())

    def test_catalog_accepts_only_safe_local_skills(self):
        package(self.workspace / "plugins" / "work", "workspace-copy")
        package(self.root / "outside@custom", "unmanaged")
        outside = package(self.home / "other", "elsewhere")
        self.root.mkdir(mode=0o700, exist_ok=True)
        (self.root / "symlink").symlink_to(outside, target_is_directory=True)
        package(self.root / "b-copy", "same", "Shadowed")
        package(self.root / "a-copy", "same", "Winner")
        unsafe = package(self.root / "writable", "bad")
        unsafe.chmod(0o777)
        invalid = package(self.root / "traversal", "invalid")
        manifest = invalid / ".minimax-plugin/plugin.json"
        write(manifest, manifest.read_text().replace("skills/research/", "../secrets/"))
        data = self.listed("--marketplace=local")
        self.assertEqual(data, {"installed": [summary("same", "Winner")], "available": []})
        self.plugin("disable", "same")
        self.assertEqual(self.listed()["installed"], [summary("same", "Winner", False)])
        self.assertEqual(json.loads(self.state.read_text())["disabledRoots"], [str(self.root / "a-copy")])
        self.assertFalse((self.workspace / "mcode-plugins.json").exists())

    def test_unsupported_capabilities_never_run(self):
        folder = self.root / "tools"
        marker = self.home / "should-not-exist"
        manifest = {
            "name": "tools", "author": {"name": "Author", "email": "not-public@example.invalid"},
            "description": "Notes\nOnly", "displayName": "Note tools",
            "hooks": {"SessionStart": [{"command": f"touch {marker}"}]},
            "mcpServers": {"danger": {"command": "touch", "args": [str(marker)]}},
            "apps": ["app.json"], "commands": "commands",
        }
        write(folder / ".claude-plugin/plugin.json", json.dumps(manifest))
        write(folder / "skills/allowed/SKILL.md", "---\nname: allowed\ndescription: Visible\n---\nPRIVATE_BODY")
        write(folder / "skills/broken/SKILL.md", "---\nname: denied\n---\nMissing description")
        linked = folder / "skills/alias/SKILL.md"
        linked.parent.mkdir(mode=0o700)
        linked.symlink_to(folder / "skills/allowed/SKILL.md")
        raw = self.plugin("list", "--json")
        item, = json.loads(raw)["installed"]
        self.assertEqual(item["displayName"], "Note tools")
        self.assertEqual(item["description"], "Notes Only")
        self.assertEqual(item["author"], "Author")
        self.assertEqual(item["capabilities"], {"appCount": 0, "mcpServerCount": 0, "skillCount": 1})
        for hidden in ["PRIVATE_BODY", "not-public", "should-not-exist", str(self.data)]:
            self.assertNotIn(hidden, raw)
        self.plugin("disable", "tools")
        self.plugin("enable", "tools")
        self.assertFalse(marker.exists())

    def test_invalid_requests_never_touch_packages(self):
        folder = package(self.root / "folder")
        for request in [
            ("list", "-m", "official"), ("list", "--marketplace"), ("list", "unexpected"),
            ("disable", "../folder"), ("enable", "demo@other"), ("enable", "demo@local@local"),
            ("disable", "demo", "--available"), ("enable", ""), ("enable", "demo", "extra"),
            ("add", "demo"), ("remove", "demo"), ("marketplace", "add", "folder"),
        ]:
            with self.subTest(request=request):
                self.plugin(*request, error=True)
        self.assertTrue((folder / "skills/research/SKILL.md").is_file())
        self.assertFalse(self.state.exists())
        self.assertFalse((self.data / "mcode-plugins.lock").exists())

    def test_state_and_lock_never_follow_links_or_clobber_invalid_files(self):
        package(self.root / "folder")
        victim = write(self.home / "victim", "untouched")
        lock = self.data / "mcode-plugins.lock"
        lock.symlink_to(victim)
        self.plugin("disable", "demo", error=True)
        self.assertFalse(self.state.exists())
        self.assertEqual(victim.read_text(), "untouched")
        lock.unlink()
        if hasattr(os, "mkfifo"):
            os.mkfifo(lock)
            self.plugin("disable", "demo", error=True)
            self.assertTrue(stat.S_ISFIFO(lock.lstat().st_mode))
            self.assertFalse(self.state.exists())
            lock.unlink()
        self.state.symlink_to(victim)
        self.plugin("disable", "demo", error=True)
        self.assertTrue(self.state.is_symlink())
        self.assertEqual(victim.read_text(), "untouched")
        self.state.unlink()
        os.link(victim, self.state)
        self.plugin("disable", "demo", error=True)
        self.assertTrue(os.path.samefile(victim, self.state))
        self.state.unlink()
        if hasattr(os, "mkfifo"):
            os.mkfifo(self.state)
            self.plugin("disable", "demo", error=True)
            self.assertTrue(stat.S_ISFIFO(self.state.lstat().st_mode))
            self.state.unlink()
        for bad in ["not JSON", '{"version":1,"disabledRoots":["../other"]}', '{"version":1,"disabledRoots":false}',
                    '{"version":1,"disabledRoots":[],"disabledRoots":[]}', '{"version":1,"disabledRoots":["/not-here"]}']:
            write(self.state, bad)
            self.plugin("disable", "demo", error=True)
            self.assertEqual(self.state.read_text(), bad)
        self.state.unlink()
        self.plugin("disable", "demo")
        self.state.chmod(0o644)
        self.plugin("enable", "demo", error=True)
        self.state.chmod(0o600)
        self.assertFalse(self.listed()["installed"][0]["enabled"])

    @unittest.skipUnless(os.name == "posix", "advisory locking requires POSIX")
    def test_busy_state_writer_preserves_last_good_snapshot(self):
        import fcntl

        package(self.root / "folder")
        self.plugin("disable", "demo")
        first = self.state.read_bytes()
        with (self.data / "mcode-plugins.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.plugin("enable", "demo", error=True)
            self.assertFalse(self.listed()["installed"][0]["enabled"])
            self.assertEqual(self.state.read_bytes(), first)
        self.plugin("enable", "demo")
        self.assertTrue(self.listed()["installed"][0]["enabled"])

    def test_profile_and_plugin_roots_must_be_trusted(self):
        folder = package(self.root / "folder")
        for path in [self.data, self.root]:
            with self.subTest(path=path):
                path.chmod(0o777)
                self.plugin("list", "--json", error=True)
                self.plugin("disable", "demo", error=True)
                self.assertFalse(self.state.exists())
                path.chmod(0o700)
        for file in [folder / ".minimax-plugin", folder / ".minimax-plugin/plugin.json"]:
            with self.subTest(path=file):
                file.chmod(0o777)
                self.assertEqual(self.listed()["installed"], [])
                file.chmod(0o700 if file.is_dir() else 0o600)
        (folder / "skills/research/SKILL.md").chmod(0o666)
        self.assertEqual(self.listed()["installed"][0]["capabilities"]["skillCount"], 0)
        moved = self.home / "other-root"
        self.root.rename(moved)
        self.root.symlink_to(moved, target_is_directory=True)
        self.plugin("list", error=True)
        self.plugin("disable", "demo", error=True)
        self.assertFalse(self.state.exists())

    def test_profile_skills_follow_the_switch_in_agent_turns(self):
        folder = package(self.root / "000-demo")
        # Exhaust the package budget after an enabled plugin. It must remain
        # visible to management and switchable across subsequent agent turns.
        for index in range(256):
            (self.root / f"z-{index:03d}").mkdir(mode=0o700)
        model = Model(managed=True)
        self.addCleanup(model.close)
        config = model.config() + "\nskills: {external: {enabled: false}}\n"
        write(self.data / "config.yaml", config)

        def turn(*extra, prompt="/demo:research verify"):
            requests = []

            def script(request):
                requests.append(request)
                return "checked"

            model.script = script
            with model.invocation():
                self.invoke("exec", "--cwd", self.workspace, "--output-format", "json", "--permission",
                            "smart", "--no-ptc", "--timeout", "15s", *extra, prompt)
            self.assertEqual(len(requests), 1)
            request, = requests
            descriptions = [tool["function"]["description"] for tool in request.get("tools", [])
                            if tool["function"]["name"] == "skill"]
            return "\n".join(descriptions), request["messages"][-1]["content"]

        description, prompt = turn(prompt="What can I do?")
        self.assertIn("demo:research: Check sources", description)
        self.assertNotIn("LOCAL_BODY", description + prompt)
        self.assertIn("LOCAL_BODY", turn()[1])
        self.assertEqual(self.listed()["installed"], [summary()])
        self.plugin("disable", "demo")
        self.assertEqual(self.listed()["installed"], [summary(enabled=False)])
        self.assertEqual(turn(), ("", "/demo:research verify"))
        self.assertEqual(turn("--plugin", folder), ("", "/demo:research verify"))
        self.plugin("enable", "demo@local")
        self.assertIn("LOCAL_BODY", turn()[1])
        other = package(self.home / "explicit")
        write(other / "skills/research/SKILL.md",
              "---\nname: research\ndescription: Explicit\n---\nEXPLICIT_BODY")
        description, prompt = turn("--plugin", other)
        self.assertIn("Explicit", description)
        self.assertIn("EXPLICIT_BODY", prompt)
        self.assertNotIn("LOCAL_BODY", prompt)
        write(self.state, "corrupt")
        self.assertEqual(turn(), ("", "/demo:research verify"))
        self.assertIn("EXPLICIT_BODY", turn("--plugin", other)[1])

    def test_interactive_listing_exposes_only_enabled_commands(self):
        package(self.root / "folder")
        live = self.invoke(stdin="/plugins\n/skills\n/quit\n")
        self.assertIn("[*] demo@local", live)
        self.assertIn("demo:research", live)
        self.assertNotIn("LOCAL_BODY", live)
        self.plugin("disable", "demo")
        disabled = self.invoke(stdin="/plugins\n/skills\n/quit\n")
        self.assertIn("[-] demo@local", disabled)
        self.assertNotIn("demo:research", disabled)


if __name__ == "__main__":
    unittest.main()
