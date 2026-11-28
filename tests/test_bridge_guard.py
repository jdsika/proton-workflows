"""Guard tests for protonflow.bridge: no sockets, no Bridge, no credentials."""
import hashlib
import imaplib
import pathlib
import tempfile
import unittest
from unittest import mock

import fakeimap
from protonflow import bridge


class ReadOnlyTests(unittest.TestCase):
    def setUp(self):
        self.server = fakeimap.standard_server()
        self.conn = fakeimap.make_connection(bridge.ReadOnlyIMAP4, self.server)

    def test_reads_work(self):
        typ, data = self.conn.select('"INBOX"', readonly=True)
        self.assertEqual(typ, "OK")
        self.assertEqual(self.conn.selected, "INBOX")
        self.assertEqual(self.conn.uidvalidity, self.server.boxes["INBOX"]["uidvalidity"])
        typ, _ = self.conn.uid("FETCH", "1", "(UID)")
        self.assertEqual(typ, "OK")
        self.assertTrue(any(line.startswith(b"T0 EXAMINE") for line in self.server.sent))

    def test_write_methods_refused(self):
        self.conn.select('"INBOX"', readonly=True)
        for call in (lambda: self.conn.select('"INBOX"'),
                     lambda: self.conn.copy("1", '"Archive"'),
                     lambda: self.conn.store("1", "+FLAGS", "(\\Seen)"),
                     lambda: self.conn.uid("MOVE", "1", '"Archive"'),
                     lambda: self.conn.uid("STORE", "1", "+FLAGS", "(\\Flagged)"),
                     lambda: self.conn.create('"Folders/New"'),
                     lambda: self.conn.expunge(),
                     lambda: self.conn.append('"INBOX"', None, None, b"x")):
            sent_before = len(self.server.sent)
            with self.assertRaises(PermissionError):
                call()
            self.assertEqual(len(self.server.sent), sent_before, "refused command must not reach the server")
        self.assertIsNone(self.conn.literal)
        self.assertEqual(self.server.ids("INBOX"), ["A", "B", "C"])

    def test_xatom_bypass_refused(self):
        self.conn.select('"INBOX"', readonly=True)
        with self.assertRaises(PermissionError):
            self.conn.xatom("UID MOVE", "1", '"Archive"')
        with self.assertRaises(PermissionError):
            self.conn.xatom("uid", "move", "1", '"Archive"')
        self.assertNotIn("UID MOVE", imaplib.Commands)
        self.assertEqual(self.server.ids("INBOX"), ["A", "B", "C"])

    def test_raw_send_refused(self):
        with self.assertRaises(PermissionError):
            self.conn.send(b"T9 UID MOVE 1 Archive\r\n")
        self.assertEqual(self.server.sent, [])

    def test_sub_verb_smuggling_refused(self):
        self.conn.select('"INBOX"', readonly=True)
        with self.assertRaises(PermissionError):
            self.conn._simple_command("UID", "MOVE 1 Archive")
        with self.assertRaises(PermissionError):
            self.conn._simple_command("NOOP\r\nT9 UID MOVE 1 Archive")
        with self.assertRaises(PermissionError):
            self.conn.fetch("1", "(UID)\r\nT9 UID MOVE 1 Archive")
        self.assertEqual(self.server.ids("INBOX"), ["A", "B", "C"])

    def test_close_refused(self):
        self.conn.select('"INBOX"', readonly=True)
        with self.assertRaises(PermissionError):
            self.conn.close()
        with self.assertRaises(PermissionError):
            self.conn._simple_command("CLOSE")
        self.conn.unselect()
        self.assertIsNone(self.conn.selected)

    def test_staged_literal_refused_for_every_verb(self):
        self.conn.select('"INBOX"', readonly=True)
        self.conn.literal = b"x"
        with self.assertRaises(PermissionError) as ctx:
            self.conn.uid("FETCH", "1", "(UID)")
        self.assertIn("literal", str(ctx.exception))
        self.assertIsNone(self.conn.literal)
        self.assertFalse(any(b"FETCH" in line for line in self.server.sent))

    def test_empty_argument_refused(self):
        with self.assertRaises(PermissionError):
            self.conn.select("", readonly=True)
        with self.assertRaises(PermissionError):
            self.conn.status("", "(MESSAGES)")
        self.assertEqual(self.server.sent, [])


class GatedTests(unittest.TestCase):
    def setUp(self):
        self.server = fakeimap.standard_server()
        self.conn = fakeimap.make_connection(bridge.GatedIMAP4, self.server)

    def refused(self, call):
        # Refused by the guard, or (e.g. Python 3.13.18) already by imaplib's own
        # argument checks; either way nothing may reach the server.
        sent_before = len(self.server.sent)
        with self.assertRaises((PermissionError, ValueError)):
            call()
        self.assertEqual(len(self.server.sent), sent_before)

    def guard_refuses(self, call):
        # For arguments imaplib passes through unchanged on every version:
        # the guard itself must refuse them.
        sent_before = len(self.server.sent)
        with self.assertRaises(PermissionError):
            call()
        self.assertEqual(len(self.server.sent), sent_before)

    def test_store_only_system_flags(self):
        self.conn.select('"INBOX"')
        for flags in ("(\\Flagged extra)", "(custom)", "()"):
            self.guard_refuses(lambda: self.conn.uid("STORE", "1", "+FLAGS.SILENT", flags))
        self.refused(lambda: self.conn.uid("STORE", "1", "+FLAGS.SILENT", "\\Flagged extra"))
        self.assertEqual(self.conn.uid("STORE", "1", "+FLAGS.SILENT", "(\\Seen)")[0], "OK")

    def test_list_keeps_the_empty_reference(self):
        self.assertEqual(self.conn.list()[0], "OK")
        self.guard_refuses(lambda: self.conn.status('""', "(MESSAGES)"))

    def test_uid_sets_are_limited_to_1000(self):
        self.conn.select('"INBOX"')
        self.assertEqual(self.conn.uid("STORE", "1:1000", "+FLAGS.SILENT", "(\\Seen)")[0], "OK")
        self.guard_refuses(lambda: self.conn.uid("STORE", "1:1001", "+FLAGS.SILENT", "(\\Seen)"))
        self.guard_refuses(lambda: self.conn.uid("STORE", "1001:1", "+FLAGS.SILENT", "(\\Seen)"))
        self.guard_refuses(lambda: self.conn.uid("MOVE", "1:500,600:1100", '"Folders/Work"'))

    def test_plain_expunge_refused_even_in_labels(self):
        self.server.add_message("Labels/Todo", "A")
        self.conn.select('"Labels/Todo"')
        self.guard_refuses(lambda: self.conn.expunge())

    def test_system_mailboxes_not_deleted_or_renamed(self):
        self.refused(lambda: self.conn.delete('"INBOX"'))
        self.refused(lambda: self.conn.delete("inbox"))
        self.refused(lambda: self.conn.rename('"INBOX"', '"Folders/Old"'))
        self.refused(lambda: self.conn.delete('"Trash"'))
        self.refused(lambda: self.conn.rename('"Sent"', '"Folders/Sent"'))
        self.assertEqual(self.conn.delete('"Folders/Work/Sub"')[0], "OK")

    def test_expunge_and_deleted_only_under_labels(self):
        self.conn.select('"INBOX"')
        self.refused(self.conn.expunge)
        self.refused(lambda: self.conn.uid("EXPUNGE", "1"))
        self.refused(self.conn.close)
        self.refused(lambda: self.conn.uid("STORE", "1", "+FLAGS", "(\\Deleted)"))
        self.refused(lambda: self.conn.store("1", "+FLAGS.SILENT", "(\\Seen \\Deleted)"))
        self.refused(lambda: self.conn.uid("STORE", "1", "+FLAGS", "(\\deleted)"))
        self.assertEqual(self.conn.uid("STORE", "1", "+FLAGS.SILENT", "(\\Flagged)")[0], "OK")
        self.conn.unselect()

        self.server.add_message("Labels/Todo", "A")
        self.conn.select('"Labels/Todo"')
        self.assertEqual(self.conn.uid("STORE", "1", "+FLAGS.SILENT", "(\\Deleted)")[0], "OK")
        self.assertEqual(self.conn.uid("EXPUNGE", "1")[0], "OK")
        self.assertEqual(self.server.ids("Labels/Todo"), [])

    def test_protected_destinations_and_sources(self):
        self.conn.select('"INBOX"')
        for dest in ("Trash", "Spam", "Drafts", "Sent", "All Mail"):
            self.refused(lambda: self.conn.uid("MOVE", "1", bridge.mailbox_arg(dest)))
            self.refused(lambda: self.conn.uid("COPY", "1", bridge.mailbox_arg(dest)))
            self.refused(lambda: self.conn.copy("1", bridge.mailbox_arg(dest)))
            self.refused(lambda: self.conn.append(bridge.mailbox_arg(dest), None, None, b"x"))
            self.assertIsNone(self.conn.literal)
        self.refused(lambda: self.conn.uid("COPY", "1", '"Trash"', None))  # trailing None
        self.refused(lambda: self.conn.xatom("UID MOVE", "1", '"Trash"'))
        self.assertEqual(self.conn.uid("MOVE", "1", '"Folders/Work"')[0], "OK")
        self.assertEqual(self.server.ids("Folders/Work"), ["A"])
        self.conn.unselect()

        for source in ("Trash", "Spam", "Drafts", "Sent", "All Mail"):
            self.server.add_message(source, "X")
            self.conn.select(bridge.mailbox_arg(source))
            self.refused(lambda: self.conn.uid("COPY", "1", '"Labels/Todo"'))
            self.refused(lambda: self.conn.uid("MOVE", "1", '"INBOX"'))
            self.conn.unselect()

    def test_selected_tracking(self):
        self.assertIsNone(self.conn.selected)
        self.conn.select('"Folders/Work"', readonly=True)
        self.assertEqual(self.conn.selected, "Folders/Work")
        typ, _ = self.conn.select('"Folders/Nope"')
        self.assertEqual(typ, "NO")
        self.assertIs(self.conn.selected, bridge.UNKNOWN)
        self.assertIsNone(self.conn.uidvalidity)
        self.conn.select('"Labels/Todo"')
        self.assertEqual(self.conn.selected, "Labels/Todo")
        self.conn.unselect()
        self.assertIsNone(self.conn.selected)

    def test_writes_need_a_confirmed_selection(self):
        # Nothing selected yet (low-level path: imaplib's uid() would already
        # refuse on state, the guard must refuse on its own as well).
        self.refused(lambda: self.conn._simple_command("UID", "MOVE", "1", '"Folders/Work"'))
        self.refused(lambda: self.conn._simple_command("UID", "STORE", "1", "+FLAGS.SILENT", "(\\Flagged)"))
        self.refused(lambda: self.conn._simple_command("EXPUNGE"))
        self.conn.select('"INBOX"')
        self.assertEqual(self.conn.uid("STORE", "1", "+FLAGS.SILENT", "(\\Flagged)")[0], "OK")
        # A failed SELECT through the low-level path: the fake, like gluon,
        # keeps INBOX selected, and the guard must not pretend to know that.
        typ, _ = self.conn._simple_command("SELECT", '"Folders/Nope"')
        self.assertEqual(typ, "NO")
        self.assertIs(self.conn.selected, bridge.UNKNOWN)
        self.assertEqual(self.server.selected, "INBOX")
        for call in (lambda: self.conn.uid("MOVE", "1", '"Folders/Work"'),
                     lambda: self.conn.uid("COPY", "1", '"Labels/Todo"'),
                     lambda: self.conn.uid("STORE", "1", "+FLAGS.SILENT", "(\\Flagged)"),
                     self.conn.expunge,
                     lambda: self.conn._simple_command("CLOSE")):
            self.refused(call)
        self.assertEqual(self.conn.uid("FETCH", "1", "(UID)")[0], "OK")  # reads still fine
        self.conn.select('"INBOX"')
        self.assertEqual(self.conn.selected, "INBOX")
        self.assertEqual(self.conn.uid("MOVE", "1", '"Folders/Work"')[0], "OK")

    def test_raw_close_is_refused_everywhere(self):
        # CLOSE expunges every \Deleted message, also other clients' ones.
        for mailbox in ('"INBOX"', '"Labels/Todo"'):
            self.conn.select(mailbox)
            self.guard_refuses(lambda: self.conn._simple_command("CLOSE"))
            self.guard_refuses(lambda: self.conn.xatom("CLOSE"))
        with self.assertRaises(PermissionError):
            self.conn.close()  # the method itself is never used

    def test_literal_smuggling_refused(self):
        self.conn.select('"INBOX"')
        self.conn.literal = b"Trash"
        with self.assertRaises(PermissionError) as ctx:
            self.conn.uid("MOVE", "1")
        self.assertIn("literal", str(ctx.exception))
        self.assertIsNone(self.conn.literal)
        self.conn.literal = b"Trash"
        self.refused(lambda: self.conn.uid("COPY", "1"))
        self.conn.literal = b"Trash"
        self.refused(lambda: self.conn.create("Folders/X"))
        self.conn.literal = lambda response: b"x"  # callable literals never pass, not even for APPEND
        self.refused(lambda: self.conn._simple_command("APPEND", '"Folders/Work"'))
        self.assertIsNone(self.conn.literal)
        self.assertEqual(self.server.ids("INBOX"), ["A", "B", "C"])
        # APPEND is refused even into an allowed mailbox: no tool writes messages.
        self.refused(lambda: self.conn.append('"Folders/Work"', None, None, b"x"))

    def test_store_replace_and_huge_ranges_refused(self):
        self.conn.select('"INBOX"')
        self.guard_refuses(lambda: self.conn.uid("STORE", "1", "FLAGS.SILENT", "(\\Seen)"))
        self.guard_refuses(lambda: self.conn.uid("MOVE", "1:4294967295", '"Folders/Work"'))

    def test_argument_grammar(self):
        self.conn.select('"INBOX"')
        for call in (lambda: self.conn.uid("MOVE", '1 "Trash"'),                 # space smuggles the destination
                     lambda: self.conn.uid("MOVE", "1", ""),                     # empty argument
                     lambda: self.conn.uid("MOVE", "1", "Folders/Work", "x"),    # too many arguments
                     lambda: self.conn.uid("MOVE", "1"),                         # too few
                     lambda: self.conn.uid("MOVE", "abc", '"Folders/Work"'),     # not a UID set
                     lambda: self.conn.uid("MOVE", "0", '"Folders/Work"'),       # 0 is not a UID
                     lambda: self.conn.uid("MOVE", "1:*", '"Folders/Work"'),     # "*" addresses unplanned messages
                     lambda: self.conn.uid("MOVE", ",1", '"Folders/Work"'),      # leading comma
                     lambda: self.conn.uid("MOVE", "1", '"&!!-"'),               # invalid modified UTF-7 (lenient decode would give "")
                     lambda: self.conn.uid("MOVE", "1", '"&AAA-"'),              # decodes to a control character
                     lambda: self.conn.uid("MOVE", "1", '"Folders/Work'),        # unterminated quote
                     lambda: self.conn.uid("MOVE", "1", "Folders/Work extra"),   # atom with a space
                     lambda: self.conn.uid("MOVE", "1", "{5}"),                  # literal syntax
                     lambda: self.conn.uid("MOVE", "1", '"trash"'),              # case-folded protected name
                     lambda: self.conn.uid("MOVE", "1", '"Trash/"'),             # trailing delimiter
                     lambda: self.conn.uid("STORE", "1", "+FLAGS.SILENT", "\\Flagged extra"),
                     lambda: self.conn.uid("STORE", "1", "FLAGZ", "(\\Flagged)"),
                     lambda: self.conn.uid("STORE", "1", "+FLAGS.SILENT"),
                     lambda: self.conn.uid("STORE", "1", "+FLAGS.SILENT", "(\\Flagged)", "x"),
                     lambda: self.conn.uid("EXPUNGE", "1 2"),
                     lambda: self.conn.delete(""),
                     lambda: self.conn.delete('"Folders/Work" "Folders/Work/Sub"'),
                     lambda: self.conn.rename('"Folders/Work"', '"Trash"'),      # M6: target is checked too
                     lambda: self.conn.rename('"Folders/Work"', '"INBOX"'),
                     lambda: self.conn._simple_command("RENAME", '"Folders/Work"'),
                     lambda: self.conn._simple_command("SELECT", '"INBOX" "Trash"'),
                     lambda: self.conn._simple_command("SELECT"),
                     lambda: self.conn.subscribe('"Folders/Work"'),             # write verb without a grammar
                     lambda: self.conn.create("Folders/&bad")):                  # undecodable modified UTF-7
            self.refused(call)
        self.assertEqual(self.server.ids("INBOX"), ["A", "B", "C"])
        self.assertEqual(self.conn.uid("STORE", "1:2,3", "-FLAGS", "(\\Seen \\Flagged)")[0], "OK")
        self.assertEqual(self.conn.uid("COPY", "1", "Folders/Work")[0], "OK")  # bare atom is fine
        self.assertEqual(self.conn.uid("MOVE", "2:3", '"Folders/Work"')[0], "OK")
        self.assertEqual(self.server.ids("Folders/Work"), ["A", "B", "C"])

    def test_non_ascii_mailbox_names(self):
        name = "Folders/Übersicht & Co"
        self.assertEqual(self.conn.create(bridge.mailbox_arg(name))[0], "OK")
        self.assertIn("Folders/&ANw-bersicht &- Co", self.server.boxes)
        self.conn.select(bridge.mailbox_arg(name))
        self.assertEqual(self.conn.selected, name)
        self.conn.unselect()
        self.assertEqual(self.conn.delete(bridge.mailbox_arg(name))[0], "OK")
        self.assertNotIn("Folders/&ANw-bersicht &- Co", self.server.boxes)


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.plan = pathlib.Path(self.tmp.name) / "plan.json"
        self.plan.write_bytes(b'{"plan_id": "p1"}')
        self.digest = hashlib.sha256(self.plan.read_bytes()).hexdigest()
        self.approved = self.plan.with_name("plan.json.approved")

    def test_missing_approval(self):
        with self.assertRaises(PermissionError):
            bridge.verify_approval(self.plan)

    def test_hash_mismatch_is_refused_without_leaking_hashes(self):
        other = "f" * 64
        self.approved.write_text(f"{other}  approved by nobody\n", encoding="utf-8")
        with self.assertRaises(PermissionError) as ctx:
            bridge.verify_approval(self.plan)
        text = str(ctx.exception)
        self.assertNotIn(other, text)
        self.assertNotIn(self.digest, text)
        self.assertIn(self.digest[:12], text)

    def test_matching_hash_with_free_text(self):
        self.approved.write_text(f"{self.digest.upper()}  reviewed and approved 2026-01-01\n", encoding="utf-8")
        self.assertEqual(bridge.verify_approval(self.plan), self.digest)

    def test_regenerated_plan_loses_approval(self):
        self.approved.write_text(self.digest, encoding="utf-8")
        self.plan.write_bytes(b'{"plan_id": "p1", "actions": []}')
        with self.assertRaises(PermissionError):
            bridge.verify_approval(self.plan)

    def test_connect_checks_approval_before_credentials(self):
        with mock.patch.object(bridge.creds, "bridge_imap", side_effect=AssertionError("must not fetch creds")):
            with self.assertRaises(PermissionError):
                bridge.connect("test", approved_plan=self.plan)


class Mutf7Tests(unittest.TestCase):
    def test_rfc_example_roundtrip(self):
        name = "~peter/mail/日本語/台北"
        encoded = bridge.encode_mutf7(name)
        self.assertEqual(encoded, "~peter/mail/&ZeVnLIqe-/&U,BTFw-")
        self.assertEqual(bridge.decode_mutf7(encoded), name)

    def test_ampersand_and_ascii(self):
        self.assertEqual(bridge.encode_mutf7("Folders/A & B"), "Folders/A &- B")
        self.assertEqual(bridge.decode_mutf7("Folders/A &- B"), "Folders/A & B")
        self.assertEqual(bridge.mailbox_arg('Folders/Say "hi"'), '"Folders/Say \\"hi\\""')
        self.assertEqual(bridge.mailbox_name('"Folders/Say \\"hi\\""'), 'Folders/Say "hi"')
        self.assertEqual(bridge.mailbox_name(b'"Folders/&AOQ-"'), "Folders/ä")
        for bad in ("&bad", "&AOQ", "&A-", "&AA-"):
            with self.assertRaises(PermissionError):
                bridge.mailbox_name(bad)


if __name__ == "__main__":
    unittest.main()


class RefreshCapabilitiesTest(unittest.TestCase):
    def test_capabilities_are_reread_after_login(self):
        # Bridge's greeting lacks MOVE/UIDPLUS/UNSELECT; they appear after login.
        server = fakeimap.standard_server()
        server.capabilities = ("IMAP4REV1", "IDLE", "ID", "STARTTLS", "MOVE", "UIDPLUS", "UNSELECT")
        conn = fakeimap.make_connection(bridge.ReadOnlyIMAP4, server)
        conn.capabilities = ("IMAP4REV1", "IDLE", "ID", "STARTTLS")  # what imaplib cached at connect
        caps = bridge.refresh_capabilities(conn)
        self.assertIn("UIDPLUS", caps)
        self.assertIn("UIDPLUS", conn.capabilities)
