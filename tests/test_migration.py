"""One-way v2 history import, with an optional fresh capture from the published CLI."""

import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest

if __package__:
    from .workflows.model import KEY, Model
else:
    from workflows.model import KEY, Model


ROOT = Path(__file__).resolve().parents[1]
BIN = Path(os.environ.get("MCODE_BIN", ROOT / "mcode")).resolve()
OFFICIAL = os.environ.get("MCODE_OFFICIAL_BIN")
QUESTION = "Read guide.txt 🦋 你好"
ANSWER = "Read ✓ ORCHID-47"
AGAIN = "Remember the marker? 🐈"
REPLY = "Second reply 🦊"
GUIDE = "The marker is ORCHID-47.\n"
RESULT = "     1→" + GUIDE
HIDDEN = "omit-source-metadata"
PNG = ("iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAFklEQVR4nGNo+L+U"
       "JMQwqmFUw/DVAAAvOSQf2mDPFgAAAABJRU5ErkJggg==")
IMAGE = {"type": "image", "mimeType": "image/png", "data": PNG}
READ = {"type": "toolCall", "id": "call_read1", "name": "read", "arguments": {"path": "guide.txt"}}
WIRE_READ = {"type": "function", "id": "call_read1",
             "function": {"name": "read", "arguments": '{"path":"guide.txt"}'}}


def text(value):
    return {"type": "text", "text": value}


def row(index, role, content, turn="turn_one", **extra):
    return {"message_id": f"msg-{index}", "turn_id": turn,
            "message": {"role": role, "content": content, "timestamp": 1700000000000 + index, **extra}}


def user(index, prompt, turn="turn_one", *, image=False):
    # The prefix includes a non-BMP character so code-point and byte slicing
    # both produce observably different results from JavaScript's UTF-16.
    prefix = f"<system-reminder>🔒 {HIDDEN}</system-reminder>\n\n"
    body = [text(prefix + prompt)]
    if image:
        body.append(IMAGE.copy())
    span = {"startOffset": len(prefix.encode("utf-16le")) // 2,
            "endOffset": len((prefix + prompt).encode("utf-16le")) // 2}
    return row(index, "user", body, turn, canonicalTextRange=span)


def transcript():
    """Sanitized six-row 0.9.4 capture. See test_published_cli for live regeneration."""
    return [
        user(1, QUESTION, image=True),
        row(2, "assistant", [copy.deepcopy(READ)], stopReason="toolUse", api="openai-completions",
            provider="custom_provider:workflow", model="workflow-model", responseId="chatcmpl-test"),
        row(3, "toolResult", [text(RESULT)], toolCallId="call_read1", toolName="read",
            isError=False, details={"textFile": {"path": HIDDEN, "content": GUIDE}}),
        row(4, "assistant", [text(ANSWER)], stopReason="stop"),
        user(5, AGAIN, "turn_two"),
        row(6, "assistant", [text(REPLY)], "turn_two", stopReason="stop"),
    ]


def serialized(rows):
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode()


def expected_messages():
    return [
        {"role": "user", "content": [text(QUESTION),
                                     {"type": "image_url", "image_url": {"url": "data:image/png;base64," + PNG}}]},
        {"role": "assistant", "content": None, "tool_calls": [WIRE_READ]},
        {"role": "tool", "content": RESULT, "tool_call_id": "call_read1", "name": "read", "is_error": False},
        {"role": "assistant", "content": ANSWER},
        {"role": "user", "content": AGAIN},
        {"role": "assistant", "content": REPLY},
    ]


def stamp(path):
    info = path.stat()
    return info.st_ino, info.st_mtime_ns, info.st_mode, path.read_bytes()


class Migration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mcode-migration-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "selected workspace"
        self.home = self.root / "home"
        self.source = self.root / "export" / "messages.jsonl"
        self.profile = self.home / ".minimax-migrate"
        self.config = self.root / "loopback.yaml"
        for directory in (self.work, self.home, self.profile, self.source.parent):
            directory.mkdir(mode=0o700)
        self.env = {"HOME": str(self.home), "PATH": os.defpath, "LANG": "C.UTF-8",
                    "TMPDIR": str(self.root), "NO_COLOR": "1"}
        self.model = Model(managed=True)
        self.addCleanup(self.model.close)
        self.env.update(ALL_PROXY=self.model.origin, NO_PROXY="127.0.0.1")
        self.config.write_text(self.model.config(), encoding="utf-8")
        self.config.chmod(0o600)
        self.requests = []

        def script(request):
            self.requests.append(request)
            return "Resumed OK"

        self.model.script = script

    def invoke(self, *args, status=0, workspace=None, profile="migrate"):
        with self.model.invocation():
            proc = subprocess.run(
                [BIN, "--cwd", workspace or self.work, "--profile", profile, *args],
                cwd=self.root, env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, timeout=15,
            )
        self.assertEqual(proc.returncode, status, (args, proc.stdout, proc.stderr))
        self.assertNotIn(KEY, proc.stdout + proc.stderr)
        self.assertNotIn(HIDDEN, proc.stdout + proc.stderr)
        if status:
            self.assertEqual(proc.stdout, "")
            self.assertTrue(proc.stderr)
        if not args or args[0] != "exec":
            self.assertFalse(self.model.workers, "An import unexpectedly contacted the provider")
        return proc

    def receipt(self, source=None):
        output = self.invoke("session", "import", source or self.source, "--json")
        self.assertEqual(output.stderr, "")
        result = json.loads(output.stdout)
        self.assertEqual(result["cwd"], str(self.work))
        self.assertIn("workspace is unverified", result["warning"])
        self.assertIn("provider", result["warning"])
        self.assertTrue(result["sessionId"])
        return result

    def snapshot(self, session_id):
        path, = (self.profile / "miniblood" / "sessions").glob(f"*/{session_id}.json")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn(HIDDEN, raw)
        self.assertNotIn(KEY, raw)
        saved = json.loads(raw)
        self.assertEqual(saved["id"], session_id)
        self.assertEqual(saved["cwd"], str(self.work))
        return saved

    def round_trip(self, source, *, latest=False):
        before = stamp(source)
        receipt = self.receipt(source)
        self.assertEqual(receipt["title"], QUESTION)
        self.assertEqual(receipt["messageCount"], 6)
        session_id = receipt["sessionId"]
        saved = self.snapshot(session_id)
        self.assertEqual(saved["title"], QUESTION)
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(saved["messages"], expected_messages())
        self.assertLessEqual(saved.keys(), {"version", "createdAt", "updatedAt", "updatedSubMs",
                                            "revision", "title", "id", "cwd", "messages"})
        self.assertEqual(stamp(source), before)
        self.assertFalse(any(self.work.iterdir()), "Replayed a historical tool")
        args = ["exec", "--config", self.config, "--output-format", "json"]
        for kwargs in ({"workspace": self.root}, {"profile": "other"}):
            self.invoke(*args, "--session", session_id, "Wrong workspace?", status=4, **kwargs)
            self.assertFalse(self.model.workers)
        resume = ["--continue"] if latest else ["--session", session_id]
        count = len(self.requests)
        result = json.loads(self.invoke(*args, *resume, "Finish?").stdout)
        self.assertEqual(result["sessionId"], session_id)
        self.assertEqual(result["output"], "Resumed OK")
        self.assertEqual(len(self.requests), count + 1)
        messages = self.requests[-1]["messages"]
        self.assertEqual(messages[0]["role"], "system")
        self.assertNotIn(HIDDEN, json.dumps(messages))
        expected = expected_messages()
        # Chat Completions sends the call ID. The native session also retains
        # the name and error flag used by other provider protocols.
        del expected[2]["name"], expected[2]["is_error"]
        self.assertEqual(messages[1:], [*expected, {"role": "user", "content": "Finish?"}])
        self.assertEqual(self.snapshot(session_id)["revision"], 2)
        self.assertEqual(stamp(source), before)
        return session_id

    def test_round_trip(self):
        self.source.write_bytes(serialized(transcript()))
        self.source.chmod(0o400)
        os.mkfifo(self.source.with_name("manifest.json"))
        os.mkfifo(self.source.with_name("llm-call.json"))
        first = self.round_trip(self.source, latest=True)
        second = self.receipt()["sessionId"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.snapshot(first)["revision"], 2)
        self.assertEqual(self.snapshot(second)["revision"], 1)

    @unittest.skipUnless(OFFICIAL, "Set MCODE_OFFICIAL_BIN and MCODE_UPSTREAM to regenerate the v2 transcript")
    def test_published_cli(self):
        official = Path(OFFICIAL).resolve(strict=True)
        reference = json.loads((ROOT / "parity/golden.json").read_bytes())["metadata"]["reference"]
        bundle = hashlib.sha256()
        for path in sorted([official, *official.parent.glob("chunks/*.js")]):
            bundle.update(path.relative_to(official.parent).as_posix().encode() + b"\0")
            bundle.update(hashlib.sha256(path.read_bytes()).digest())
        self.assertEqual(bundle.hexdigest(), reference["bundleSha256"], "Unexpected official CLI bundle")
        self.assertIn("MCODE_UPSTREAM", os.environ)
        guard = Path(os.environ["MCODE_UPSTREAM"]).resolve() / "test/network-deny.mjs"
        self.assertEqual(hashlib.sha256(guard.read_bytes()).hexdigest(),
                         "41ce47dfa70e5a3b600c5e223626ebc02c4c745a8f6073efc1a7ed3de3c0bf16")
        home, data, work, tmp = (self.root / ("official " + key) for key in ("home", "data", "work", "tmp"))
        for directory in (home, data, work, tmp):
            directory.mkdir(mode=0o700)
        audit = self.root / "unexpected-network.log"
        node = shutil.which("node")
        self.assertIsNotNone(node)
        env = {
            **self.env, "HOME": str(home), "PATH": str(Path(node).parent) + os.pathsep + os.defpath,
            "TMPDIR": str(tmp), "MAVIS_DATA_DIR": str(data), "NODE_OPTIONS": "--import=" + guard.as_uri(),
            "MCODE_TEST_ALLOWED_ORIGIN": self.model.origin, "MCODE_TEST_NETWORK_AUDIT": str(audit),
            "MCODE_TEST_MANAGED_OFFLINE": "1",
            **{f"XDG_{key.upper()}_HOME": str(home / key) for key in ("data", "cache", "config")},
        }
        cfg = self.root / "official.yaml"
        cfg.write_text(self.model.config().replace(
            "        limit:", "        modalities: { input: [text, image], output: [text] }\n        limit:"
        ), encoding="utf-8")
        cfg.chmod(0o600)
        (work / "small.png").write_bytes(base64.b64decode(PNG))
        (work / "guide.txt").write_text(GUIDE, encoding="utf-8")

        def run(*args):
            with self.model.invocation():
                proc = subprocess.run([official, *args], env=env, cwd=work, stdin=subprocess.DEVNULL,
                                      capture_output=True, text=True, timeout=90, umask=0o077)
            self.assertFalse(audit.exists(), "Published CLI attempted a disallowed network connection")
            self.assertEqual(proc.returncode, 0, proc.stderr[-1000:])
            return proc.stdout

        self.assertEqual(run("--version").strip(), "0.9.4")
        native_script = self.model.script
        replies = iter([WIRE_READ, ANSWER, REPLY])
        self.model.script = lambda request: next(replies)
        common = ("exec", "--config", cfg, "--permission", "full", "--output-format", "json")
        first = json.loads(run(*common, "--file", "small.png", QUESTION))
        second = json.loads(run(*common, "--continue", AGAIN))
        self.assertEqual(first["output"], ANSWER)
        self.assertEqual(second["output"], REPLY)
        self.assertEqual(first["sessionId"], second["sessionId"])
        self.assertEqual(self.model.calls, 3)
        source, = (data / "v2/sessions").rglob("messages.jsonl")
        self.model.script = native_script
        self.assertNotEqual(self.round_trip(source), first["sessionId"])

    def test_explicit_import_no_automatic_discovery_or_profile_initialization(self):
        path = self.profile / "v2/sessions/example/messages.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(serialized(transcript()))
        config = self.profile / "config.yaml"
        config.write_text("invalid: [", encoding="utf-8")
        config.chmod(0o600)
        before = stamp(config)
        # --continue must not search the v2 directory.
        self.invoke("exec", "--config", self.config, "--continue", "Continue?", status=4)
        self.assertFalse(self.model.workers)
        self.assertFalse((self.profile / "miniblood").exists())
        self.assertIn("session import", self.invoke("session", "import", "--help").stdout)
        for args in [[], ["import"], ["import", "--json"], ["migrate", path],
                     ["import", path, path], ["import", path, "--unknown"]]:
            with self.subTest(args=args):
                self.invoke("session", *args, status=2)
        self.assertFalse((self.profile / "miniblood").exists())
        relative = os.path.relpath(path, self.work)
        output = self.invoke("session", "import", relative).stdout
        self.assertIn("workspace is unverified", output)
        self.assertIn("provider", output)
        self.assertIn("--session", output)
        self.assertEqual(stamp(config), before)
        snapshot, = (self.profile / "miniblood/sessions").glob("*/*.json")
        self.assertIn(snapshot.stem, output)
        self.assertEqual(self.snapshot(snapshot.stem)["messages"], expected_messages())

    def test_parallel_results_are_data_and_hidden_fields_stay_out(self):
        write = {"type": "toolCall", "id": "call_2", "name": "write", "thoughtSignature": HIDDEN,
                 "arguments": {"path": "unexpected.txt", "content": "雪", "extra": [1, False, None]}}
        rows = transcript()[:4]
        rows[0]["message"].update(genuineUserQueryText="Show the plan",
                                  canonicalTextRange={"startOffset": 0, "endOffset": 0},
                                  goal={"objective": HIDDEN}, approvals=[HIDDEN], plan=True)
        rows[0]["turn_config"] = {"system_prompt": HIDDEN, "model": {"baseURL": HIDDEN},
                                  "tools": [{"tool_name": "read", "description": HIDDEN, "schema": {}}]}
        rows[0]["history_artifact"] = {"schemaVersion": 1, "generation": 1, "producedBy": "tool_trim",
                                      "parentSnapshot": {"generation": 0, "compactionId": HIDDEN,
                                                         "revision": "sha256:" + "1" * 64}}
        rows[1]["message"]["content"] = [
            {"type": "thinking", "thinking": HIDDEN, "thinkingSignature": HIDDEN},
            dict(text("One "), textSignature=HIDDEN), text("step"), READ, write,
        ]
        rows[1]["message"]["provider_data"] = {"identity": HIDDEN}
        rows.insert(2, row(7, "toolResult", [text("Denied"), text("No changes")], toolCallId="call_2",
                           toolName="write", isError=True, details={"content": HIDDEN}))
        rows[-1]["message_id"] = "214"
        self.source.write_bytes(serialized(rows).rstrip(b"\n").replace(b"\n", b"\r\n"))
        before = stamp(self.source)
        receipt = self.receipt()
        self.assertEqual(receipt["title"], "Show the plan")
        saved = self.snapshot(receipt["sessionId"])
        for key in ("goal", "approvals", "model", "plan", "todos", "usage", "parentId"):
            self.assertNotIn(key, saved)
        messages = saved["messages"]
        self.assertEqual(messages[0]["content"][0], text("Show the plan"))
        self.assertEqual(messages[1]["content"], "One step")
        first, second = messages[1]["tool_calls"]
        self.assertEqual(first, WIRE_READ)
        self.assertEqual(second["id"], "call_2")
        self.assertEqual(second["function"]["name"], "write")
        self.assertEqual(json.loads(second["function"]["arguments"]), write["arguments"])
        self.assertEqual(messages[2], {"role": "tool", "content": "Denied\nNo changes", "tool_call_id": "call_2",
                                       "name": "write", "is_error": True})
        self.assertEqual(messages[3:], expected_messages()[2:4])
        self.assertFalse(any(self.work.iterdir()), "Replayed a historical write")
        self.assertEqual(stamp(self.source), before)

    def rejected(self, raw):
        self.source.write_bytes(raw)
        before = stamp(self.source)
        error = self.invoke("session", "import", self.source, "--json", status=1).stderr
        self.assertEqual(stamp(self.source), before)
        self.assertFalse((self.profile / "miniblood").exists(), error)
        return error

    def test_incomplete_or_ambiguous_pairing(self):
        u, call, result, reply, u2, reply2 = transcript()
        parallel = copy.deepcopy(call)
        parallel["message"]["content"].append(dict(READ, id="call_extra"))
        repeated = copy.deepcopy(call)
        repeated["message"]["content"].append(READ)
        another_call = dict(call, message_id="msg-later", turn_id="turn_two")
        another_result = dict(result, message_id="msg-final", turn_id="turn_two")
        failures = {
            "no user": [reply], "pending user": [u], "missing result": [u, call],
            "no final answer": [u, call, result], "orphan": [u, result, reply],
            "interleaved": [u, call, reply, result], "new prompt": [u, call, u2, result, reply],
            "reused tool ID": [u, call, result, reply, u2, another_call, another_result, reply2],
            "incomplete group": [u, parallel, result, reply], "duplicate call": [u, repeated, result, reply],
            "duplicate result": [u, call, result, dict(result, message_id="msg-dup"), reply],
            "duplicate message": [u, call, result, dict(reply, message_id=u["message_id"])],
            "wrong turn": [u, call, dict(result, turn_id="turn_two"), reply],
            "reopened turn": [u, reply, dict(u2, turn_id="turn_one"), dict(reply2, turn_id="turn_one")],
            "bad suffix": [u, reply, u2],
        }
        for label, sequence in failures.items():
            with self.subTest(label=label):
                self.rejected(serialized(sequence))

    def test_multiple_tool_groups_and_malformed_reimport(self):
        u, call, result, reply = transcript()[:4]
        second = row(5, "assistant", [dict(READ, id="second")], stopReason="toolUse")
        output = row(6, "toolResult", [text("Again")], toolCallId="second", toolName="read", isError=False)
        rows = [u, call, result, second, output, reply]
        self.source.write_bytes(serialized(rows))
        session_id = self.receipt()["sessionId"]
        messages = self.snapshot(session_id)["messages"]
        self.assertEqual(messages[3]["tool_calls"][0]["id"], "second")
        self.assertEqual(messages[4]["tool_call_id"], "second")
        existing, = self.profile.rglob("*.json")
        before = stamp(existing)
        output["message"]["content"].append(IMAGE)
        self.source.write_bytes(serialized(rows))
        error = self.invoke("session", "import", self.source, status=1).stderr
        self.assertIn("Only text tool results", error)
        self.assertEqual(list(self.profile.rglob("*.json")), [existing])
        self.assertEqual(stamp(existing), before)

    def test_invalid_records(self):
        changes = [
            (0, {"role": "system"}), (0, {"role": "custom"}), (0, {"role": "compactionSummary"}),
            (0, {"archonCompaction": {}}), (0, {"timestamp": None}), (0, {"content": []}),
            (0, {"genuineUserQueryText": ""}), (0, {"genuineUserQueryText": 42}),
            (0, {"canonicalTextRange": None}), (0, {"canonicalTextRange": {"startOffset": 1, "endOffset": 9999}}),
            (0, {"canonicalTextRange": {"startOffset": -1, "endOffset": 4}}),
            (0, {"canonicalTextRange": {"startOffset": 1.5, "endOffset": 4}}),
            (0, {"content": "🐱x", "canonicalTextRange": {"startOffset": 1, "endOffset": 3}}),
            (0, {"content": "x🐱", "canonicalTextRange": {"startOffset": 0, "endOffset": 2}}),
            (0, {"content": [text(HIDDEN), text(QUESTION)]}),
            (1, {"content": [dict(READ, arguments="{}")]}), (1, {"content": [dict(READ, id="")]}),
            (1, {"content": [dict(READ, name="")]}), (1, {"content": [dict(READ, arguments=[])]}),
            (1, {"stopReason": "error"}), (2, {"isError": 1}), (2, {"toolName": "write"}),
            (2, {"toolCallId": "absent"}), (2, {"content": [IMAGE]}), (2, {"content": [text(1)]}),
            (3, {"content": [{"type": "thinking", "thinking": HIDDEN}]}), (3, {"stopReason": "aborted"}),
            (3, {"content": [dict(text(ANSWER), type="custom")]}), (3, {"content": ANSWER}),
        ]
        for index, fields in changes:
            with self.subTest(index=index, fields=fields):
                rows = transcript()
                rows[index]["message"].update(fields)
                self.rejected(serialized(rows))
        for index, fields in [(0, {"message_id": "bad"}), (0, {"turn_id": ""}), (0, {"message": None}),
                              (0, {"extra": HIDDEN}), (0, {"history_artifact": {}}), (0, {"turn_config": {}}),
                              (3, {"turn_config": {"system_prompt": HIDDEN, "model": {}}})]:
            with self.subTest(index=index, fields=fields):
                rows = transcript()
                rows[index].update(fields)
                self.rejected(serialized(rows))

    def test_strict_jsonl_and_resource_limits(self):
        raw = serialized(transcript())
        for label, data in {
            "empty": b"", "blank record": b"\n" + raw, "partial suffix": raw + b'{"message_id":',
            "not JSONL": json.dumps(transcript()).encode(),
            "invalid UTF-8": raw.replace(ANSWER.encode(), b"broken\xff"),
            "lone surrogate": raw.replace(ANSWER.encode(), b"broken\\ud800"),
            "duplicate key": raw.replace(b'"role": "user"', b'"role": "system", "ro\\u006ce": "user"', 1),
            "duplicate argument": raw.replace(b'"path": "guide.txt"', b'"path": "a", "path": "b"', 1),
            "non-finite": raw.replace(b"1700000000001", b"1e9999", 1),
            "too deep": raw.replace(b'"details":', b'"ignored":' + b"[" * 33 + b"]" * 33 + b',"details":', 1),
            "too many values": raw.replace(b'"details":', b'"ignored":[' + b"0," * 65536 + b'0],"details":', 1),
        }.items():
            with self.subTest(label=label):
                self.rejected(data)
        self.assertIn("8 MiB", self.rejected(raw + b" " * (8 * 1024 * 1024 + 1)))
        with self.source.open("wb") as stream:
            stream.truncate(32 * 1024 * 1024 + 1)
        error = self.invoke("session", "import", self.source, status=1).stderr
        self.assertIn("32 MiB", error)
        self.assertFalse((self.profile / "miniblood").exists())

    def test_record_limit_does_not_publish_a_valid_prefix(self):
        rows = []
        for i in range(5000):
            turn = f"turn_{i}"
            rows.append(row(i * 2, "user", "Hi", turn, genuineUserQueryText="Hi"))
            rows.append(row(i * 2 + 1, "assistant", [text("Ack")], turn))
        raw = serialized(rows)
        self.assertIn("10,000", self.rejected(raw + serialized([user(10000, "More?")])))
        self.source.write_bytes(raw)
        self.assertEqual(self.receipt()["messageCount"], 10000)

    def test_bad_image_or_reference_is_not_a_file_request(self):
        trap = self.root / "attachment.png"
        os.mkfifo(trap)
        cases = [
            {"type": "image", "mimeType": "image/png", "path": str(trap)},
            {"type": "image_url", "image_url": {"url": self.model.origin + "/never"}},
            dict(IMAGE, data="invalid base64"), dict(IMAGE, data="AAAA"), dict(IMAGE, data=""),
            dict(IMAGE, mimeType="image/jpeg"), dict(IMAGE, mimeType="image/png;evil"),
            dict(IMAGE, mimeType="video/mp4"), dict(IMAGE, data=PNG[:-3] + "h=="),
        ]
        for image in cases:
            with self.subTest(image=image):
                rows = transcript()
                rows[0]["message"]["content"][1] = image
                self.rejected(serialized(rows))
        rows = transcript()
        rows[0]["message"]["content"].extend([IMAGE] * 20)
        self.rejected(serialized(rows))
        rows = transcript()
        rows[0]["message"]["content"][1]["data"] = "AAAA" * (5 * 1024 * 1024 // 3 + 2)
        self.assertIn("5 MiB", self.rejected(serialized(rows)))

    def test_symlinks_and_special_files(self):
        self.source.write_bytes(serialized(transcript()))
        before = stamp(self.source)
        link = self.root / "link.jsonl"
        link.symlink_to(self.source)
        folder = self.root / "folder"
        folder.symlink_to(self.source.parent, target_is_directory=True)
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        for path in (self.root / "missing", self.source.parent, link, folder / self.source.name,
                     folder / ".." / "export" / self.source.name, fifo, Path(os.devnull)):
            with self.subTest(path=path):
                self.invoke("session", "import", path, status=1)
                self.assertFalse((self.profile / "miniblood").exists())
                self.assertEqual(stamp(self.source), before)


if __name__ == "__main__":
    unittest.main()
