"""Bunny parity checks through a real PTY with the loopback workflow model.

Run after building mcode. Set MCODE_BIN to select another candidate binary.
"""

import hashlib
import json
import sqlite3
import stat
import sys
import unittest
from contextlib import closing

sys.dont_write_bytecode = True
import test_terminal as terminal


def tool(name, args, identity):
    return {
        "type": "function",
        "id": f"call_{identity}",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def names(request):
    return {entry["function"]["name"] for entry in request.get("tools", [])}


def system(request):
    return "\n".join(m["content"] for m in request["messages"] if m["role"] == "system")


class Bunny(unittest.TestCase):
    def setUp(self):
        # Use the same terminal setup and credential isolation as the TUI suite,
        # without inheriting or rerunning the rest of its test cases.
        self.cli = terminal.Terminal()
        self.addCleanup(self.cli.doCleanups)
        self.cli.setUp()
        self.requests = []
        self.pending = []
        self.model = self.cli.model(self.reply)

    def reply(self, request):
        self.requests.append(request)
        if not self.pending:
            raise AssertionError("Unexpected provider call")
        reply = self.pending.pop(0)
        return reply(request) if callable(reply) else reply

    def turn(self, prompt, *replies):
        self.pending = [*replies, "Finished locally"]
        start = len(self.requests)
        output = self.cli.submit(prompt)
        self.assertIsNone(self.model.error)
        self.assertFalse(self.pending, output[-1000:])
        return self.requests[start:]

    def call(self, name, /, **args):
        requests = self.turn("Run " + name, tool(name, args, len(self.requests)))
        self.assertIn(name, names(requests[0]))
        self.assertEqual(len(requests), 2)
        last = requests[-1]["messages"][-1]
        self.assertEqual(last["role"], "tool")
        return json.loads(last["content"].removeprefix("Error: "))

    def space(self, operation, **args):
        response = self.call("bunny_task_space_" + operation, **args)
        self.assertTrue(response.get("ok"), response)
        self.assertEqual(response["command"], "space " + operation.replace("_", " "))
        return response["response"]

    def database(self):
        path, = (self.cli.data / "miniblood" / "bunny").glob("*/bunny.sqlite")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        return path

    def test_selected_space_ledger_reset_restart_and_archive(self):
        self.cli.start("--bunny")
        self.assertIn(b"not found", self.cli.submit("/space missing"))
        self.assertFalse((self.cli.data / "miniblood" / "bunny").exists())
        space = self.space("create", name="发布 Project", projects=["../metadata"])["space"]
        sid = space["id"]
        self.assertIn(sid.encode(), self.cli.submit("/space"))
        self.assertIn(sid.encode(), self.cli.submit("/space 发布 Project"))
        entry = self.call("working_state", action="add", kind="correction", text="Use Atlas board",
                          replaces="old name", scope=f"space:{sid}")
        self.assertEqual(entry["status"], "active")
        replacement = self.call("working_state", action="update", entry_id=entry["id"],
                                text="Use Atlas Weekly")
        self.assertEqual(replacement["supersedes"], entry["id"])
        self.assertEqual(replacement["scope"], f"space:{sid}")
        self.call("working_state", action="add", kind="constraint", text="Keep release IDs")
        reset, = self.turn("/new-bunny check")
        self.assertIn("Use Atlas Weekly", system(reset))
        self.assertNotIn("Use Atlas board", system(reset))
        self.assertEqual([m["content"] for m in reset["messages"] if m["role"] == "user"], ["check"])
        self.cli.finish()
        self.cli.start("--bunny")
        resumed, = self.turn("Check the saved space")
        self.assertIn("Use Atlas Weekly", system(resumed))
        self.assertIn("Keep release IDs", system(resumed))
        self.cli.submit("/space clear")
        cleared, = self.turn("Check without a selection")
        self.assertNotIn("Use Atlas Weekly", system(cleared))
        self.assertIn("Keep release IDs", system(cleared))
        self.assertIn(sid.encode(), self.cli.submit("/space " + sid))
        self.assertEqual(self.space("delete", space_id=sid)["deletedSpaceId"], sid)
        self.assertEqual(self.space("list")["spaces"], [])
        self.assertIn(b"not found", self.cli.submit("/space " + sid))
        self.cli.finish()
        path = self.database()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertIsNotNone(db.execute("SELECT deleted_ms FROM spaces WHERE id=?", (sid,)).fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM entries").fetchone()[0], 3)
        self.assertFalse((self.cli.data / "bunny").exists())

    def test_conflicts_and_scope_isolation(self):
        self.cli.start("--bunny")
        first = self.space("create", name="First")["space"]["id"]
        second = self.space("create", name=first)["space"]["id"]
        self.assertNotEqual(first, second)
        self.assertIn(b"Selected space: First", self.cli.submit("/space " + first))
        initial = self.space("context_read", space_id=first)
        revision = initial["revision"]
        self.assertEqual(revision, hashlib.sha256(initial["summary"].encode()).hexdigest()[:12])
        changed = self.space("context_write", space_id=first, revision=revision, summary="Exclusive fact")
        self.assertTrue(changed["changed"])
        conflict = self.call("bunny_task_space_context_write", space_id=first, revision=revision,
                             summary="stale overwrite")
        self.assertEqual(conflict["error"]["code"], "SPACE_CONTEXT_CONFLICT")
        self.assertEqual(conflict["error"]["details"]["current_revision"], changed["revision"])
        self.assertEqual(self.space("context_read", space_id=first)["summary"], "Exclusive fact")
        self.assertIn("Exclusive fact", system(self.turn("What is selected?")[0]))
        self.cli.finish()
        other = self.cli.workspace.parent / "another"
        other.mkdir()
        self.cli.workspace = other
        self.cli.start("--bunny")
        self.assertEqual(self.space("list")["spaces"], [])
        self.assertFalse(self.call("bunny_task_space_get", space_id=first)["ok"])
        self.assertNotIn("Exclusive fact", system(self.requests[-1]))
        self.cli.finish()
        self.cli.start()
        request, = self.turn("Which tools are available?")
        self.assertFalse({"working_state", "assignment_create", "bunny_task_space_list"} & names(request))
        self.assertNotIn("Bunny workspace context", system(request))
        self.cli.finish()

    def test_store_rejects_misdirected_or_public_files_without_overwriting_them(self):
        self.cli.start("--bunny")
        self.space("create", name="Private")
        self.cli.finish()
        path = self.database()
        original = path.read_bytes()
        outside = self.cli.workspace.parent / "unrelated"
        outside.write_bytes(b"untouched")
        sidecar = path.with_name(path.name + "-journal")
        self.cli.start("--bunny")
        sidecar.symlink_to(outside)
        error = self.call("bunny_task_space_create", name="Not written")
        self.assertEqual(error["error"]["code"], "BUNNY_STORE_ERROR")
        self.assertEqual(outside.read_bytes(), b"untouched")
        sidecar.unlink()
        path.chmod(0o644)
        error = self.call("bunny_task_space_list")
        self.assertEqual(error["error"]["code"], "BUNNY_STORE_ERROR")
        path.chmod(0o600)
        self.cli.finish()
        self.assertEqual(path.read_bytes(), original)
        other = self.cli.workspace.parent / "other"
        other.mkdir()
        self.cli.workspace = other
        copied = path.parent.parent / hashlib.sha256(str(other).encode()).hexdigest() / path.name
        copied.parent.mkdir(mode=0o700)
        copied.write_bytes(original)
        copied.chmod(0o600)
        self.cli.start("--bunny")
        error = self.call("bunny_task_space_create", name="Wrong workspace")
        self.assertEqual(error["error"]["code"], "BUNNY_STORE_ERROR")
        self.assertNotIn("Private", system(self.requests[-1]))
        self.cli.finish()
        self.assertEqual(copied.read_bytes(), original)

    def test_lock_timeout_preserves_the_last_commit_and_allows_later_writes(self):
        self.cli.start("--bunny")
        first = self.space("create", name="First")["space"]
        with closing(sqlite3.connect(self.database())) as db:
            db.execute("BEGIN EXCLUSIVE")
            failed = self.call("bunny_task_space_update", space_id=first["id"], name="Lost write")
            self.assertEqual(failed["error"]["code"], "BUNNY_STORE_ERROR")
            self.assertIn("busy", failed["error"]["message"])
            db.rollback()
        self.assertEqual(self.space("get", space_id=first["id"])["space"]["name"], "First")
        saved = self.space("update", space_id=first["id"], name="After release")
        self.assertEqual(saved["space"]["name"], "After release")
        self.cli.finish()

    def test_section_conflict_and_write_agree_on_unicode_boundaries(self):
        self.cli.start("--bunny")
        sid = self.space("create", name="Release")["space"]["id"]
        initial = self.space("context_read", space_id=sid)
        first = "## A\nOld\n  \t## In code\nStill A"
        following = "##\u3000B\nKeep"
        saved = self.space("context_write", space_id=sid, revision=initial["revision"],
                           summary=first + "\n" + following)
        sections = [{"heading": "## A", "content": "New"}]
        stale = self.call("bunny_task_space_context_write", space_id=sid, revision=initial["revision"],
                          sections=sections)
        self.assertEqual(stale["error"]["code"], "SPACE_CONTEXT_CONFLICT")
        self.assertEqual(stale["error"]["details"]["current_sections"], [{"heading": "## A", "content": first}])
        self.space("context_write", space_id=sid, revision=saved["revision"], sections=sections)
        self.assertEqual(self.space("context_read", space_id=sid)["summary"], "## A\n\nNew\n\n" + following)
        self.cli.finish()

    def test_successful_context_write_can_end_a_turn(self):
        self.cli.start("--bunny")
        sid = self.space("create", name="Writing")["space"]["id"]
        self.cli.submit("/space " + sid)
        before = self.space("context_read", space_id=sid)
        change = {"space_id": sid, "revision": before["revision"], "summary": "New draft", "end_turn": True}
        self.pending = [tool("bunny_task_space_context_write", change, "edit_context")]
        calls = self.model.calls
        output = self.cli.submit("Update and stop")
        self.assertIn(b"Updated the task space context.", output)
        self.assertIsNone(self.model.error)
        self.assertEqual(self.model.calls, calls + 1)
        self.assertIn("New draft", system(self.turn("What changed?")[0]))
        stale = self.call("bunny_task_space_context_write", **change)
        self.assertEqual(stale["error"]["code"], "SPACE_CONTEXT_CONFLICT")
        self.cli.finish()

    def test_permission_and_plan_guards_precede_any_write(self):
        self.cli.start("--bunny", "--permission=ask")
        for name, args in [
            ("working_state", {"action": "add", "kind": "constraint", "text": "No write"}),
            ("bunny_task_space_create", {"name": "No create"}),
            ("assignment_create", {"space": "absent", "title": "No child", "content": "Do nothing",
                                   "user_words": "Do nothing", "done_when": ["Nothing"]}),
        ]:
            self.pending = [tool(name, args, name), "Permission handled"]
            self.cli.send("Attempt " + name + "\r")
            self.cli.read_until(b"Approve once")
            self.cli.send("n\r")
            self.assertIn(b"Permission handled", self.cli.read_until(terminal.PROMPT))
            self.assertIsNone(self.model.error)
            self.assertIn("denied", self.requests[-1]["messages"][-1]["content"])
            self.assertFalse((self.cli.data / "miniblood" / "bunny").exists())
        self.assertIn(b"Plan mode on", self.cli.submit("/plan"))
        request, = self.turn("Check the plan tool list")
        self.assertFalse({"working_state", "assignment_create", "bunny_task_space_list"} & names(request))
        self.assertNotIn("Bunny workspace context", system(request))
        self.cli.finish()

    def test_foreground_assignment_reuses_the_recorded_child(self):
        self.cli.start("--bunny", "--permission=smart")
        space = self.space("create", name="Release")["space"]
        args = {
            "space": space["id"],
            "title": "Check release",
            "content": "Inspect the release checklist",
            "user_words": "Check the release",
            "agent_name": "explore",
            "done_when": ["Report missing items"],
            "request_id": "release-1",
        }
        parent, child, settled = self.turn(
            "Start an inspection", tool("assignment_create", args, "dispatch"), "Inspection complete"
        )
        self.assertIn("assignment_create", names(parent))
        self.assertFalse({"working_state", "assignment_create", "task", "task_append", "write", "bash"} & names(child))
        self.assertIn("Report missing items", child["messages"][-1]["content"])
        self.assertIn("Release", child["messages"][-1]["content"])
        report = json.loads(settled["messages"][-1]["content"])
        self.assertTrue(report.get("ok"), report)
        self.assertEqual(report["result"]["report"]["summary"], "Inspection complete")
        self.assertFalse(report["result"]["reused"])
        retry = self.call("assignment_create", **args)
        self.assertTrue(retry["result"]["reused"])
        session = report["result"]["sessionId"]
        self.assertTrue(session)
        self.assertEqual(retry["result"]["sessionId"], session)
        page = self.space("ledger_read", space_id=space["id"], limit=1)
        self.assertEqual(page["entries"][0]["action"], "task.completed")
        self.assertEqual(page["entries"][0]["payload"]["sessionId"], session)
        previous = self.space("ledger_read", space_id=space["id"], cursor=page["nextCursor"])
        self.assertEqual([e["action"] for e in previous["entries"]], ["task.dispatched", "space.created"])
        self.space("delete", space_id=space["id"])
        replay = self.call("assignment_create", **args)
        self.assertTrue(replay["result"]["reused"])
        self.assertEqual(replay["result"]["sessionId"], session)
        self.cli.finish()

    def test_outdated_peer_archiving_during_dispatch_cannot_close_questions(self):
        self.cli.start("--bunny", "--permission=smart")
        space_id = self.space("create", name="Release")["space"]["id"]
        question = self.call("working_state", action="add", kind="open_question", text="Which build?")
        path = self.database()

        def archive_before_child_returns(request):
            # Simulate another client that predates the archive guard. The
            # current client must still check the space during settlement.
            self.assertNotIn("assignment_create", names(request))
            with closing(sqlite3.connect(path)) as db:
                db.execute("UPDATE spaces SET deleted_ms=1 WHERE id=?", (space_id,))
                db.commit()
            return "Inspection complete"

        args = {
            "space": space_id,
            "title": "Check release",
            "content": "Inspect the release checklist",
            "user_words": "Check the release",
            "agent_name": "explore",
            "done_when": ["Report missing items"],
            "request_id": "release-1",
            "closes_question_ids": [question["id"]],
        }
        _, _, settled = self.turn(
            "Start an inspection", tool("assignment_create", args, "dispatch"), archive_before_child_returns
        )
        error = json.loads(settled["messages"][-1]["content"].removeprefix("Error: "))
        self.assertEqual(error["error"]["code"], "ASSIGNMENT_RECORD_ERROR")
        self.assertEqual(self.call("assignment_create", **args)["error"]["code"], "ASSIGNMENT_PENDING")
        self.assertEqual(self.call("working_state", action="list", status="active")["entries"], [question])
        self.cli.finish()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT outcome,settled_ms FROM assignments").fetchall(), [("", None)])
            self.assertEqual(db.execute("SELECT action FROM space_events").fetchall(), [("space.created",)])


if __name__ == "__main__":
    unittest.main()
