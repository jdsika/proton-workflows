"""Tests for protonflow.mail_apply against the in-memory fake server."""
import contextlib
import datetime
import hashlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

import fakeimap
from protonflow import bridge, mail_apply


def message(server, box, uid):
    m = server.boxes[box]["messages"][uid]
    return {"uid": uid, "uidvalidity": server.boxes[box]["uidvalidity"],
            "internal_id": m["internal_id"], "message_id": m["message_id"]}


class ApplyTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.server = fakeimap.standard_server()
        self.connections = []

        def fake_connect(reason, approved_plan=None, digest=None):
            self.assertIsNotNone(approved_plan, "writes need an approved plan")
            self.assertIsNotNone(digest, "the digest of the parsed bytes must be passed through")
            self.assertIn("write gate", reason)
            bridge.verify_approval(approved_plan, digest)
            conn = fakeimap.make_connection(bridge.GatedIMAP4, self.server)
            self.connections.append(conn)
            return conn

        patches = [mock.patch.object(mail_apply.bridge, "connect", fake_connect),
                   # The account's data folder holds its plans, snapshot and journals.
                   mock.patch.object(mail_apply.config, "DATA_DIR", self.tmp)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        # A snapshot directory so `check` knows which mailboxes exist.
        self.snapshot = self.tmp / "snapshots" / "snap"
        self.snapshot.mkdir(parents=True)
        boxes = [{"raw": n, "name": n, "flags": [], "selectable": True} for n in self.server.boxes]
        boxes += [{"raw": n, "name": n, "flags": ["\\Noselect"], "selectable": False} for n in ("Folders", "Labels")]
        (self.snapshot / "mailboxes.json").write_text(json.dumps(boxes), encoding="utf-8")

    def write_plan(self, actions, name="plan.json", plan_id="test-plan"):
        path = self.tmp / "plans" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"plan_id": plan_id, "created": "2026-01-01T00:00:00Z",
                                    "snapshot": str(self.snapshot), "actions": actions}), encoding="utf-8")
        return path

    @staticmethod
    def approve(path):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        path.with_name(path.name + ".approved").write_text(f"{digest}  approved in test\n", encoding="utf-8")

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = mail_apply.main([str(a) for a in argv])
        return code, out.getvalue()

    def journals(self, pattern="*.jsonl"):
        return sorted((self.tmp / "journal").glob(pattern))

    @staticmethod
    def read_lines(path):
        return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


class CheckTests(ApplyTestCase):
    def test_rejects_deep_folder_and_trash_destination(self):
        plan = self.write_plan([
            {"type": "create_folder", "path": "a/b/c/d"},
            {"type": "move_messages", "from_mailbox": "INBOX", "to_mailbox": "Trash",
             "messages": [message(self.server, "INBOX", 1)]},
            {"type": "move_messages", "from_mailbox": "Spam", "to_mailbox": "Folders/Work",
             "messages": [message(self.server, "INBOX", 1)]},
            {"type": "move_messages", "from_mailbox": "INBOX", "to_mailbox": "Labels/Todo",
             "messages": [message(self.server, "INBOX", 1)]},
            {"type": "remove_label", "label": "Todo", "messages": [{"uid": 1, "uidvalidity": 1,
                                                                   "internal_id": None, "message_id": None}]},
            {"type": "flag", "mailbox": "INBOX", "flag": "\\Deleted", "set": True,
             "messages": [message(self.server, "INBOX", 2)]},
            {"type": "create_folder", "path": "Nope/Child"},
            {"type": "rename_folder", "path": "Work", "new_path": "Other/Work"},
            {"type": "frobnicate", "path": "x"},
        ])
        code, out = self.run_cli("check", plan)
        self.assertEqual(code, 1)
        self.assertIn("4 levels", out)
        self.assertIn("'Trash' is never touched", out)
        self.assertIn("'Spam' is never touched", out)
        self.assertIn("is a label", out)
        self.assertIn("needs internal_id or message_id", out)
        self.assertIn("flag must be one of", out)
        self.assertIn("parent of 'Nope/Child' does not exist", out)
        self.assertIn("use reparent_folder", out)
        self.assertIn("unknown action type", out)
        self.assertIn("check: FAILED", out)

    def test_accepts_valid_plan_and_counts(self):
        plan = self.write_plan([
            {"type": "create_folder", "path": "Work/Deep"},
            {"type": "create_folder", "path": "Work/Deep/Deeper"},
            {"type": "create_label", "name": "Later"},
            {"type": "move_messages", "from_mailbox": "INBOX", "to_mailbox": "Folders/Work/Deep/Deeper",
             "messages": [message(self.server, "INBOX", 1), message(self.server, "INBOX", 2)]},
            {"type": "add_label", "mailbox": "INBOX", "label": "Later", "messages": [message(self.server, "INBOX", 3)]},
            {"type": "reparent_folder", "path": "Work/Sub", "new_path": "Sub"},
            {"type": "delete_empty_folder", "path": "Sub"},
        ])
        code, out = self.run_cli("check", plan)
        self.assertEqual(code, 0, out)
        self.assertIn("move_messages            1 actions        2 messages", out)
        self.assertIn("create_folder            2 actions", out)
        self.assertIn(f"sha256: {hashlib.sha256(plan.read_bytes()).hexdigest()}", out)
        self.assertEqual(self.server.sent, [])

    def test_subtree_depth_after_reparent(self):
        plan = self.write_plan([
            {"type": "create_folder", "path": "Work2"},
            {"type": "create_folder", "path": "Work2/Work3"},
            {"type": "reparent_folder", "path": "Work", "new_path": "Work2/Work3/Work"},  # Work/Sub -> level 4
        ])
        code, out = self.run_cli("check", plan)
        self.assertEqual(code, 1)
        self.assertIn("deeper than 3 levels", out)

    def test_delete_folder_with_children_rejected_offline(self):
        plan = self.write_plan([{"type": "delete_empty_folder", "path": "Work"}])
        code, out = self.run_cli("check", plan)
        self.assertEqual(code, 1)
        self.assertIn("has children", out)


class ApplyTests(ApplyTestCase):
    def test_refused_without_approval_and_on_mismatch(self):
        plan = self.write_plan([{"type": "create_label", "name": "Later"}])
        code, out = self.run_cli("apply", plan)
        self.assertEqual(code, 1)
        self.assertIn("refused: no approval file", out)
        plan.with_name("plan.json.approved").write_text("0" * 64 + "  wrong\n", encoding="utf-8")
        code, out = self.run_cli("apply", plan)
        self.assertEqual(code, 1)
        self.assertIn("does not match approved", out)
        self.assertEqual(self.connections, [])
        self.assertEqual(self.journals(), [])
        self.assertNotIn("Labels/Later", self.server.boxes)

    def test_refused_when_check_fails(self):
        plan = self.write_plan([{"type": "create_folder", "path": "a/b/c/d"}])
        self.approve(plan)
        code, out = self.run_cli("apply", plan)
        self.assertEqual(code, 1)
        self.assertIn("does not pass check", out)
        self.assertEqual(self.connections, [])

    def test_move_with_precondition_mismatch(self):
        msgs = [message(self.server, "INBOX", 1), message(self.server, "INBOX", 2), message(self.server, "INBOX", 3)]
        msgs[2]["internal_id"] = "Z"  # someone else is at uid 3 now
        plan = self.write_plan([{"type": "move_messages", "from_mailbox": "INBOX", "to_mailbox": "Folders/Work",
                                 "messages": msgs}])
        self.approve(plan)
        code, out = self.run_cli("apply", plan)
        self.assertEqual(code, 2, out)  # finished, with skips
        self.assertEqual(self.server.ids("INBOX"), ["C"])
        self.assertEqual(self.server.ids("Folders/Work"), ["A", "B"])
        header, skipped, done = self.read_lines(self.journals()[0])
        self.assertEqual(header["mode"], "apply")
        self.assertEqual(header["plan_sha256"], hashlib.sha256(plan.read_bytes()).hexdigest())
        self.assertEqual(skipped["status"], "skipped")
        self.assertEqual([m["uid"] for m in skipped["messages"]], [3])
        self.assertIn("different message", skipped["messages"][0]["reason"])
        self.assertEqual(done["status"], "done")
        self.assertEqual([(m["uid"], m["dest_uid"]) for m in done["messages"]], [(1, 1), (2, 2)])
        self.assertEqual(done["dest_uidvalidity"], self.server.boxes["Folders/Work"]["uidvalidity"])
        self.assertIn("journal sha256:", out)
        for line in out.splitlines():
            self.assertNotIn("example", line)  # never print message identifiers or contents

    def test_uidvalidity_change_skips_whole_action(self):
        msgs = [message(self.server, "INBOX", 1)]
        msgs[0]["uidvalidity"] += 1
        plan = self.write_plan([{"type": "move_messages", "from_mailbox": "INBOX", "to_mailbox": "Archive",
                                 "messages": msgs}])
        self.approve(plan)
        code, _ = self.run_cli("apply", plan)
        self.assertEqual(code, 2)
        self.assertEqual(self.server.ids("INBOX"), ["A", "B", "C"])
        lines = self.read_lines(self.journals()[0])
        self.assertEqual([l["status"] for l in lines[1:]], ["skipped"])
        self.assertIn("uidvalidity changed", lines[1]["messages"][0]["reason"])

    def test_journal_written_only_after_success(self):
        self.server.fail["UID MOVE"] = "NO move failed"
        plan = self.write_plan([
            {"type": "create_label", "name": "Later"},
            {"type": "move_messages", "from_mailbox": "INBOX", "to_mailbox": "Archive",
             "messages": [message(self.server, "INBOX", 1)]},
            {"type": "create_label", "name": "Never"},
        ])
        self.approve(plan)
        code, out = self.run_cli("apply", plan)
        self.assertEqual(code, 1)
        self.assertIn("stopped at the first error", out)
        lines = self.read_lines(self.journals()[0])
        self.assertEqual([l.get("status") for l in lines[1:]], ["done", "stopped"])
        self.assertEqual(lines[1]["type"], "create_label")
        self.assertIn("Labels/Later", self.server.boxes)
        self.assertNotIn("Labels/Never", self.server.boxes)
        self.assertEqual(self.server.ids("INBOX"), ["A", "B", "C"])

    def test_batches_of_150(self):
        for i in range(400):
            self.server.add_message("Archive", f"M{i}")
        box = self.server.boxes["Archive"]
        msgs = [message(self.server, "Archive", uid) for uid in box["messages"]]
        plan = self.write_plan([{"type": "move_messages", "from_mailbox": "Archive", "to_mailbox": "Folders/Work",
                                 "messages": msgs}])
        self.approve(plan)
        code, _ = self.run_cli("apply", plan)
        self.assertEqual(code, 0)
        moves = [l for l in self.server.sent if b" UID MOVE " in l]
        self.assertEqual(len(moves), 3)
        self.assertTrue(all(len(l.split(b" ")[3].split(b",")) <= 150 for l in moves))
        self.assertEqual(len(self.server.ids("Folders/Work")), 400)
        self.assertEqual(sum(l.get("status") == "done" for l in self.read_lines(self.journals()[0])), 3)

    def test_delete_empty_folder_refused_unless_empty(self):
        self.server.add_message("Folders/Work/Sub", "S")  # not in the snapshot: only visible live
        plan = self.write_plan([{"type": "delete_empty_folder", "path": "Work/Sub"}])
        self.approve(plan)
        code, _ = self.run_cli("apply", plan)
        self.assertEqual(code, 2)
        self.assertIn("Folders/Work/Sub", self.server.boxes)
        lines = self.read_lines(self.journals()[0])
        self.assertEqual(lines[1]["status"], "skipped")
        self.assertIn("not empty", lines[1]["reason"])

        del self.server.boxes["Folders/Work/Sub"]["messages"][1]
        plan = self.write_plan([{"type": "delete_empty_folder", "path": "Work/Sub"}], name="plan2.json",
                               plan_id="second")
        self.approve(plan)
        code, _ = self.run_cli("apply", plan)
        self.assertEqual(code, 0)
        self.assertNotIn("Folders/Work/Sub", self.server.boxes)
        self.assertEqual(len(self.journals()), 2)

    def test_add_label_skips_already_labelled(self):
        self.server.add_message("Labels/Todo", "A")  # the user labelled A before
        plan = self.write_plan([{"type": "add_label", "mailbox": "INBOX", "label": "Todo",
                                 "messages": [message(self.server, "INBOX", 1), message(self.server, "INBOX", 2)]}])
        self.approve(plan)
        code, _ = self.run_cli("apply", plan)
        self.assertEqual(code, 2)
        self.assertEqual(self.server.ids("Labels/Todo"), ["A", "B"])
        lines = self.read_lines(self.journals()[0])
        self.assertEqual([l["status"] for l in lines[1:]], ["skipped", "done"])
        self.assertEqual(lines[1]["messages"][0]["reason"], "already labelled")
        self.assertEqual([m["uid"] for m in lines[2]["messages"]], [2])
        self.assertTrue(any(line.startswith(b"T") and b" EXAMINE \"Labels/Todo\"" in line for line in self.server.sent))
        # Undo removes only what apply added.
        journal = self.journals()[0]
        self.approve(journal)
        code, _ = self.run_cli("undo", journal)
        self.assertEqual(code, 0)
        self.assertEqual(self.server.ids("Labels/Todo"), ["A"])

    def test_remove_label_requires_uidplus(self):
        self.server.capabilities = ("IMAP4REV1", "MOVE", "UNSELECT")
        uid = self.server.add_message("Labels/Todo", "A")
        plan = self.write_plan([{"type": "remove_label", "label": "Todo",
                                 "messages": [message(self.server, "Labels/Todo", uid)]}])
        self.approve(plan)
        code, out = self.run_cli("apply", plan)
        self.assertEqual(code, 1)
        self.assertIn("UIDPLUS missing", out)
        self.assertEqual(self.server.ids("Labels/Todo"), ["A"])
        self.assertFalse(any(b"STORE" in line or b"EXPUNGE" in line for line in self.server.sent))
        self.assertEqual(self.read_lines(self.journals()[0])[-1]["status"], "stopped")

    def test_failed_expunge_clears_deleted_flag(self):
        self.server.fail["UID EXPUNGE"] = "NO not now"
        uid = self.server.add_message("Labels/Todo", "A")
        plan = self.write_plan([{"type": "remove_label", "label": "Todo",
                                 "messages": [message(self.server, "Labels/Todo", uid)]}])
        self.approve(plan)
        code, _ = self.run_cli("apply", plan)
        self.assertEqual(code, 1)
        self.assertEqual(self.server.ids("Labels/Todo"), ["A"])
        self.assertNotIn("\\Deleted", self.server.boxes["Labels/Todo"]["messages"][uid]["flags"])
        self.assertEqual([l.get("status") for l in self.read_lines(self.journals()[0])[1:]], ["stopped"])

    def test_non_ascii_folder_roundtrip(self):
        plan = self.write_plan([{"type": "create_folder", "path": "Übersicht"}])
        self.approve(plan)
        code, _ = self.run_cli("apply", plan)
        self.assertEqual(code, 0)
        self.assertIn("Folders/&ANw-bersicht", self.server.boxes)
        self.assertTrue(any(b'CREATE "Folders/&ANw-bersicht"' in line for line in self.server.sent))
        journal = self.journals()[0]
        self.approve(journal)
        code, _ = self.run_cli("undo", journal)
        self.assertEqual(code, 0)
        self.assertNotIn("Folders/&ANw-bersicht", self.server.boxes)

    def test_unexpected_exception_is_journaled_and_reraised(self):
        plan = self.write_plan([{"type": "create_label", "name": "Later"},
                                {"type": "create_label", "name": "Never"}])
        self.approve(plan)
        with mock.patch.object(mail_apply.Applier, "do_create_label", side_effect=[None, ZeroDivisionError("boom")]):
            with self.assertRaises(ZeroDivisionError):
                self.run_cli("apply", plan)
        lines = self.read_lines(self.journals()[0])
        self.assertEqual(lines[-1]["status"], "stopped")
        self.assertIn("ZeroDivisionError", lines[-1]["error"])

    def test_flag_records_only_real_changes(self):
        self.server.boxes["INBOX"]["messages"][2]["flags"].add("\\Flagged")
        plan = self.write_plan([{"type": "flag", "mailbox": "INBOX", "flag": "\\Flagged", "set": True,
                                 "messages": [message(self.server, "INBOX", 1), message(self.server, "INBOX", 2)]}])
        self.approve(plan)
        code, _ = self.run_cli("apply", plan)
        self.assertEqual(code, 2)
        self.assertIn("\\Flagged", self.server.boxes["INBOX"]["messages"][1]["flags"])
        lines = self.read_lines(self.journals()[0])
        done = [l for l in lines if l.get("status") == "done"]
        self.assertEqual([m["uid"] for m in done[0]["messages"]], [1])


class UndoTests(ApplyTestCase):
    def apply_and_undo(self, actions):
        plan = self.write_plan(actions)
        self.approve(plan)
        code, out = self.run_cli("apply", plan)
        self.assertEqual(code, 0, out)
        journal = self.journals()[0]
        self.approve(journal)
        code, out = self.run_cli("undo", journal)
        self.assertEqual(code, 0, out)
        return self.read_lines(self.journals("*-undo-*.jsonl")[0])

    def test_label_and_star_in_folder_with_space(self):
        self.server.add_box("Folders/My Bank")
        uid = self.server.add_message("Folders/My Bank", "D")
        box = self.server.boxes["Folders/My Bank"]
        boxes = json.loads((self.snapshot / "mailboxes.json").read_text(encoding="utf-8"))
        boxes.append({"raw": "Folders/My Bank", "name": "Folders/My Bank", "flags": [], "selectable": True})
        (self.snapshot / "mailboxes.json").write_text(json.dumps(boxes), encoding="utf-8")
        target = message(self.server, "Folders/My Bank", uid)
        self.apply_and_undo([
            {"type": "add_label", "mailbox": "Folders/My Bank", "label": "Todo", "messages": [target]},
            {"type": "flag", "mailbox": "Folders/My Bank", "flag": "\\Flagged", "set": True, "messages": [target]},
        ])
        self.assertTrue(any(b'UID COPY 1 "Labels/Todo"' in line for line in self.server.sent))
        self.assertTrue(any(b'SELECT "Folders/My Bank"' in line for line in self.server.sent))
        self.assertEqual(self.server.ids("Labels/Todo"), [])
        self.assertEqual(box["messages"][uid]["flags"], set())

    def test_unsorted_plan_records_true_destination_uids(self):
        # Bridge pairs COPYUID sets correctly only for ascending source UIDs.
        self.server.bridge_pairing = True
        self.server.boxes["Labels/Todo"]["next_uid"] = 10
        unsorted = [message(self.server, "INBOX", uid) for uid in (3, 1, 2)]
        plan = self.write_plan([{"type": "add_label", "mailbox": "INBOX", "label": "Todo", "messages": unsorted}])
        self.approve(plan)
        code, _ = self.run_cli("apply", plan)
        self.assertEqual(code, 0)
        self.assertTrue(any(b'UID COPY 1,2,3 "Labels/Todo"' in line for line in self.server.sent))
        done = [l for l in self.read_lines(self.journals()[0]) if l.get("status") == "done"][0]
        labelled = {m["internal_id"]: uid for uid, m in self.server.boxes["Labels/Todo"]["messages"].items()}
        self.assertEqual({m["internal_id"]: m["dest_uid"] for m in done["messages"]}, labelled)

    def test_undo_refused_without_approval(self):
        plan = self.write_plan([{"type": "create_label", "name": "Later"}])
        self.approve(plan)
        self.run_cli("apply", plan)
        code, out = self.run_cli("undo", self.journals()[0])
        self.assertEqual(code, 1)
        self.assertIn("refused: no approval file", out)
        self.assertIn("Labels/Later", self.server.boxes)

    def test_undo_move_and_label_add(self):
        lines = self.apply_and_undo([
            {"type": "add_label", "mailbox": "INBOX", "label": "Todo", "messages": [message(self.server, "INBOX", 1)]},
            {"type": "move_messages", "from_mailbox": "INBOX", "to_mailbox": "Folders/Work",
             "messages": [message(self.server, "INBOX", 1), message(self.server, "INBOX", 2)]},
            {"type": "flag", "mailbox": "INBOX", "flag": "\\Seen", "set": True,
             "messages": [message(self.server, "INBOX", 3)]},
        ])
        self.assertEqual(sorted(self.server.ids("INBOX")), ["A", "B", "C"])
        self.assertEqual(self.server.ids("Folders/Work"), [])
        self.assertEqual(self.server.ids("Labels/Todo"), [])
        self.assertNotIn("\\Seen", self.server.boxes["INBOX"]["messages"][3]["flags"])
        self.assertEqual(lines[0]["mode"], "undo")
        self.assertEqual([l["type"] for l in lines[1:]], ["flag", "move_messages", "remove_label"])
        self.assertTrue(all(l["status"] == "done" for l in lines[1:]))
        # The undo journal is itself reversible.
        self.assertEqual(len(mail_apply.inverse_actions(lines[1:])), 3)

    def test_undo_locates_by_internal_id_without_copyuid(self):
        self.server.copyuid = False
        self.apply_and_undo([
            {"type": "move_messages", "from_mailbox": "INBOX", "to_mailbox": "Folders/Work",
             "messages": [message(self.server, "INBOX", 2)]},
        ])
        self.assertEqual(sorted(self.server.ids("INBOX")), ["A", "B", "C"])
        self.assertTrue(any(b'UID SEARCH HEADER X-Pm-Internal-Id "B"' in l for l in self.server.sent))

    def test_undo_removed_label_finds_folder(self):
        uid = self.server.add_message("Labels/Todo", "B")
        self.apply_and_undo([
            {"type": "remove_label", "label": "Todo", "messages": [message(self.server, "Labels/Todo", uid)]},
        ])
        self.assertEqual(self.server.ids("Labels/Todo"), ["B"])

    def test_undo_removed_label_after_a_move_and_from_sent(self):
        moved = self.server.add_message("Labels/Todo", "A")
        self.server.add_message("Sent", "S")
        sent = self.server.add_message("Labels/Todo", "S")
        plan = self.write_plan([{"type": "remove_label", "label": "Todo", "messages": [
            {**message(self.server, "Labels/Todo", moved), "folder": "INBOX"},
            {**message(self.server, "Labels/Todo", sent), "folder": "Sent"}]}])
        self.approve(plan)
        self.assertEqual(self.run_cli("apply", plan)[0], 0)
        # A later plan moves A out of the folder recorded in the journal.
        self.server.boxes["Folders/Work"]["messages"].update(
            {uid: m for uid, m in self.server.boxes["INBOX"]["messages"].items() if m["internal_id"] == "A"})
        self.server.boxes["INBOX"]["messages"] = {
            uid: m for uid, m in self.server.boxes["INBOX"]["messages"].items() if m["internal_id"] != "A"}
        journal = self.journals()[0]
        self.approve(journal)
        code, out = self.run_cli("undo", journal)
        self.assertEqual(code, 2, out)  # finished, with the Sent message skipped
        self.assertEqual(self.server.ids("Labels/Todo"), ["A"])
        undo = self.read_lines(self.journals("*-undo-*.jsonl")[0])
        reasons = [m.get("reason", "") for r in undo if r.get("status") == "skipped"
                   for m in (r.get("messages") or []) if isinstance(m, dict)]
        self.assertTrue(any("never touched" in reason for reason in reasons), undo)

    def test_undone_plan_needs_a_new_approval(self):
        plan = self.write_plan([{"type": "create_label", "name": "Later"}])
        self.approve(plan)
        self.assertEqual(self.run_cli("apply", plan)[0], 0)
        journal = self.journals()[0]
        self.approve(journal)
        # Undo with a relative path from another directory: matching is by hash, not path.
        cwd = os.getcwd()
        os.chdir(journal.parent)
        try:
            self.assertEqual(self.run_cli("undo", journal.name)[0], 0)
        finally:
            os.chdir(cwd)
        code, out = self.run_cli("apply", plan)   # the old approval no longer counts
        self.assertEqual(code, 1)
        self.assertIn("was undone", out)
        self.assertNotIn("Labels/Later", self.server.boxes)
        later = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=5)).isoformat()
        digest = hashlib.sha256(plan.read_bytes()).hexdigest()
        plan.with_name(plan.name + ".approved").write_text(f"{digest}  approved {later}\n", encoding="utf-8")
        self.assertEqual(self.run_cli("apply", plan)[0], 0)
        self.assertIn("Labels/Later", self.server.boxes)

    def test_plan_of_a_nested_account_is_refused(self):
        # init puts a second account at data/<name>, inside the default account's data folder.
        plan = self.tmp / "work" / "plans" / "p" / "plan.json"
        plan.parent.mkdir(parents=True)
        snapshot = self.tmp / "work" / "snapshots" / "s"
        snapshot.mkdir(parents=True)
        (snapshot / "mailboxes.json").write_text((self.snapshot / "mailboxes.json").read_text(encoding="utf-8"),
                                                 encoding="utf-8")
        plan.write_text(json.dumps({"plan_id": "p", "created": "", "snapshot": str(snapshot),
                                    "actions": [{"type": "create_label", "name": "Later"}]}), encoding="utf-8")
        self.approve(plan)
        code, out = self.run_cli("apply", plan)
        self.assertEqual(code, 1)
        self.assertIn("use the --env of the account it was made for", out)
        self.assertNotIn("Labels/Later", self.server.boxes)

    def test_undone_plan_stays_undone_without_its_apply_journal_and_with_a_date_only_approval(self):
        plan = self.write_plan([{"type": "create_label", "name": "Later"}])
        self.approve(plan)
        self.assertEqual(self.run_cli("apply", plan)[0], 0)
        journal = self.journals()[0]
        self.approve(journal)
        self.assertEqual(self.run_cli("undo", journal)[0], 0)
        journal.unlink()   # the undo journal itself names the plan's hash
        digest = hashlib.sha256(plan.read_bytes()).hexdigest()
        for approved in ("2099-01-01", "2099-01-01T00:00:00"):   # date only / no time zone: cannot be ordered
            plan.with_name(plan.name + ".approved").write_text(f"{digest}  approved {approved}\n", encoding="utf-8")
            code, out = self.run_cli("apply", plan)
            self.assertEqual(code, 1, out)
            self.assertIn("needs a new approval", out)
        self.assertNotIn("Labels/Later", self.server.boxes)

    def test_files_must_be_in_the_folder_for_their_kind(self):
        plan = self.tmp / "journal" / "plan.json"
        plan.parent.mkdir(exist_ok=True)
        plan.write_text(json.dumps({"plan_id": "p", "created": "", "snapshot": str(self.snapshot),
                                    "actions": [{"type": "create_label", "name": "Later"}]}), encoding="utf-8")
        self.approve(plan)
        self.assertEqual(self.run_cli("apply", plan)[0], 1)
        self.assertNotIn("Labels/Later", self.server.boxes)

    def test_dotted_plan_id_keeps_its_name_in_the_journal(self):
        plan = self.write_plan([{"type": "create_label", "name": "Later"}], plan_id="v1.2")
        self.approve(plan)
        self.assertEqual(self.run_cli("apply", plan)[0], 0)
        self.assertTrue(self.journals()[0].name.startswith("v1.2-"))

    def test_check_and_approve_explain_a_malformed_journal(self):
        bad = self.tmp / "journal" / "bad.jsonl"
        bad.parent.mkdir(exist_ok=True)
        bad.write_text('"not an object"\n', encoding="utf-8")
        code, out = self.run_cli("check", bad)
        self.assertEqual(code, 1)
        self.assertIn("not a readable protonflow journal", out)

    def test_undo_folder_operations(self):
        self.apply_and_undo([
            {"type": "create_folder", "path": "Work/New"},
            {"type": "rename_folder", "path": "Work/New", "new_path": "Work/Newer"},
            {"type": "reparent_folder", "path": "Work/Newer", "new_path": "Newest"},
            {"type": "create_label", "name": "Later"},
        ])
        for name in ("Folders/Work/New", "Folders/Work/Newer", "Folders/Newest", "Labels/Later"):
            self.assertNotIn(name, self.server.boxes)

    def test_undo_skips_actions_whose_mailbox_is_gone(self):
        plan = self.write_plan([{"type": "move_messages", "from_mailbox": "INBOX", "to_mailbox": "Folders/Work",
                                 "messages": [message(self.server, "INBOX", 1)]}])
        self.approve(plan)
        code, _ = self.run_cli("apply", plan)
        self.assertEqual(code, 0)
        del self.server.boxes["Folders/Work"]  # folder removed before the undo runs
        journal = self.journals("*.jsonl")[0]
        self.approve(journal)
        code, out = self.run_cli("undo", journal)
        self.assertEqual(code, 2, out)  # finished with skips, not stopped
        undo_journal = self.journals("*-undo-*.jsonl")[0]
        records = [json.loads(line) for line in undo_journal.read_text(encoding="utf-8").splitlines()]
        reasons = [m.get("reason", "") for r in records if r.get("status") == "skipped"
                   for m in (r.get("messages") or []) if isinstance(m, dict)]
        self.assertTrue(any("does not exist" in reason for reason in reasons), records)

    def test_double_undo_redoes(self):
        self.apply_and_undo([
            {"type": "move_messages", "from_mailbox": "INBOX", "to_mailbox": "Folders/Work",
             "messages": [message(self.server, "INBOX", 1), message(self.server, "INBOX", 2)]},
        ])
        self.assertEqual(sorted(self.server.ids("INBOX")), ["A", "B", "C"])
        undo_journal = self.journals("*-undo-*.jsonl")[0]
        self.approve(undo_journal)
        code, out = self.run_cli("undo", undo_journal)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.server.ids("INBOX"), ["C"])
        self.assertEqual(sorted(self.server.ids("Folders/Work")), ["A", "B"])

    def test_undo_of_journal_that_stopped_mid_way(self):
        for i in range(200):
            self.server.add_message("Archive", f"M{i}")
        box = self.server.boxes["Archive"]
        msgs = [message(self.server, "Archive", uid) for uid in box["messages"]]
        plan = self.write_plan([{"type": "move_messages", "from_mailbox": "Archive", "to_mailbox": "Folders/Work",
                                 "messages": msgs}])
        self.approve(plan)
        self.server.budget = {"UID MOVE": 1}  # first batch of 150 succeeds, the second fails
        code, _ = self.run_cli("apply", plan)
        self.assertEqual(code, 1)
        self.assertEqual(len(self.server.ids("Folders/Work")), 150)
        self.assertEqual(len(self.server.ids("Archive")), 50)
        self.server.budget = {}
        journal = self.journals()[0]
        self.approve(journal)
        code, out = self.run_cli("undo", journal)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.server.ids("Folders/Work"), [])
        self.assertEqual(sorted(self.server.ids("Archive")), sorted(f"M{i}" for i in range(200)))

    def test_refused_search_is_a_skip(self):
        self.server.copyuid = False
        plan = self.write_plan([{"type": "move_messages", "from_mailbox": "INBOX", "to_mailbox": "Folders/Work",
                                 "messages": [message(self.server, "INBOX", 2)]}])
        self.approve(plan)
        self.assertEqual(self.run_cli("apply", plan)[0], 0)
        self.server.fail["UID SEARCH"] = "NO search is off"
        journal = self.journals()[0]
        self.approve(journal)
        code, _ = self.run_cli("undo", journal)
        self.assertEqual(code, 2)
        self.assertEqual(self.server.ids("Folders/Work"), ["B"])
        lines = self.read_lines(self.journals("*-undo-*.jsonl")[0])
        self.assertEqual(lines[1]["status"], "skipped")
        self.assertIn("search refused", lines[1]["messages"][0]["reason"])

    def test_undo_batches_searches(self):
        self.server.copyuid = False
        for i in range(160):
            self.server.add_message("Archive", f"M{i}")
        msgs = [message(self.server, "Archive", uid) for uid in self.server.boxes["Archive"]["messages"]]
        self.apply_and_undo([{"type": "move_messages", "from_mailbox": "Archive", "to_mailbox": "Folders/Work",
                              "messages": msgs}])
        self.assertEqual(len(self.server.ids("Archive")), 160)
        searches = [line for line in self.server.sent if b" UID SEARCH " in line]
        self.assertEqual(len(searches), 2)  # 150 + 10 ids, one OR-chain each
        self.assertIn(b"OR HEADER X-Pm-Internal-Id", searches[0])

    def test_undo_keeps_non_empty_created_folder(self):
        plan = self.write_plan([{"type": "create_folder", "path": "Keep"}])
        self.approve(plan)
        self.run_cli("apply", plan)
        self.server.add_message("Folders/Keep", "K")
        journal = self.journals()[0]
        self.approve(journal)
        code, _ = self.run_cli("undo", journal)
        self.assertEqual(code, 2)
        self.assertIn("Folders/Keep", self.server.boxes)


if __name__ == "__main__":
    unittest.main()
