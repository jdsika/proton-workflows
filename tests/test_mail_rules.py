"""Tests for protonflow.mail_rules: matching, Sieve output and the retro plan."""
import unittest

from protonflow import mail_apply, mail_rules

RULES = [
    {"name": "bills", "from": ["billing@example.com"], "labels": ["Action", "Bill"], "folder": "inbox",
     "star": True},
    {"name": "weak", "from": ["@weak.example"], "labels": ["Bill", "Unverified"]},
    {"name": "kids", "from": ["@school.example"], "labels": ["Kids"], "folder": "inbox"},
    {"name": "route", "from": ["robot@example.com"], "folder": "Work"},
    {"name": "late label", "from": ["robot@example.com", "other@example.com"], "labels": ["Bill"]},
]
MAILBOXES = {"INBOX", "Archive", "Trash", "Starred", "Folders/Finance", "Folders/Work", "Folders/School",
             "Labels/Action", "Labels/Bill", "Labels/Unverified", "Labels/Kids"}
SINCE, OPEN_SINCE = "2026-01-01", "2026-09-01"
FLAGGED = "\\Flagged"


def record(internal_id, sender, date, mailbox="INBOX", uid=None, seen=False, dmarc="pass", spam_action="inbox",
           spam_score=0):
    kind = "label" if mailbox.startswith("Labels/") else "folder" if mailbox.startswith("Folders/") else (
        "virtual" if mailbox == "Starred" else "system")
    return {"internal_id": internal_id, "message_id": f"<{internal_id}@example>", "from_addr": sender,
            "from_name": None, "subject": "Invoice", "to": [], "cc": [], "date": f"{date}T08:00:00+00:00",
            "received": f"{date}T08:00:05+00:00", "bulk": False, "mailbox": mailbox, "kind": kind,
            "uid": uid or int(internal_id[1:]), "uidvalidity": 7, "seen": seen, "dmarc": dmarc,
            "spam_score": spam_score, "spam_action": spam_action}


def plan(records, mailboxes=MAILBOXES, **kw):
    return mail_rules.retro_plan(RULES, records, mailboxes, SINCE, OPEN_SINCE, {"Action"}, **kw)


def changes(actions):
    """{(type, mailbox, label/flag/target): [internal ids]}"""
    return {(a["type"], a.get("mailbox") or a.get("from_mailbox"),
             a.get("label") or a.get("flag") or a.get("to_mailbox")): [m["internal_id"] for m in a["messages"]]
            for a in actions if "messages" in a}


class MatchingTest(unittest.TestCase):
    def msg(self, sender, name=None, to=()):
        return {"from_addr": sender, "from_name": name, "subject": "Hello", "to": list(to), "cc": [], "bulk": False}

    def test_from_not_excludes_senders_and_subdomains(self):
        rule = {"name": "r", "subject": ["Hello"], "from_not": ["@shop.example", "x@y.example"], "labels": ["L"]}
        self.assertFalse(mail_rules.matches(rule, self.msg("a@mail.shop.example")))
        self.assertFalse(mail_rules.matches(rule, self.msg("x@y.example")))
        self.assertTrue(mail_rules.matches(rule, self.msg("z@y.example")))
        sieve = mail_rules.to_sieve([rule], "0" * 64)
        self.assertIn('not address :all :comparator "i;unicode-casemap" :matches "From" '
                      '["*@shop.example", "*.shop.example", "x@y.example"]', sieve)

    def test_sender_name_not_sees_the_address_like_sieve(self):
        rule = {"name": "r", "from": ["@example.com"], "sender_name_not": ["bot@"], "labels": ["L"]}
        self.assertFalse(mail_rules.matches(rule, self.msg("bot@example.com", "Friendly Name")))

    def test_recipient_brackets_are_literal(self):
        rule = {"name": "r", "recipient": ["[x]*"], "labels": ["L"]}
        self.assertTrue(mail_rules.matches(rule, self.msg("a@b.c", to=["[x]y@b.c"])))
        self.assertFalse(mail_rules.matches(rule, self.msg("a@b.c", to=["xy@b.c"])))


class RetroPlanTest(unittest.TestCase):
    def test_open_trusted_mail_gets_open_label_and_star_older_mail_only_type_labels(self):
        actions, rows = plan([record("m1", "billing@example.com", "2026-10-01"),
                              record("m2", "billing@example.com", "2026-03-01", mailbox="Folders/Finance")])
        self.assertEqual(changes(actions), {
            ("add_label", "INBOX", "Action"): ["m1"],
            ("add_label", "INBOX", "Bill"): ["m1"],
            ("add_label", "Folders/Finance", "Bill"): ["m2"],
            ("flag", "INBOX", FLAGGED): ["m1"],
        })
        self.assertEqual([(r["record"]["internal_id"], r["open"]) for r in rows], [("m1", True), ("m2", False)])

    def test_read_mail_is_not_open_even_in_inbox(self):
        actions, _ = plan([record("m1", "billing@example.com", "2026-10-01", seen=True),
                           record("m2", "billing@example.com", "2026-10-01", mailbox="Archive")])
        self.assertEqual(changes(actions), {
            ("add_label", "INBOX", "Bill"): ["m1"],
            ("add_label", "Archive", "Bill"): ["m2"],
            ("add_label", "Archive", "Action"): ["m2"],
            ("flag", "Archive", FLAGGED): ["m2"],
        })

    def test_no_open_label_or_star_without_dmarc_pass_or_with_spam_verdict_or_phishing_score(self):
        actions, rows = plan([record("m1", "billing@example.com", "2026-10-01", dmarc="fail"),
                              record("m2", "billing@example.com", "2026-10-01", dmarc=None),
                              record("m3", "billing@example.com", "2026-10-01", spam_action="spam"),
                              record("m4", "billing@example.com", "2026-10-01", spam_action="dunno"),
                              record("m5", "billing@example.com", "2026-10-01", spam_score=101)])
        self.assertEqual(changes(actions), {("add_label", "INBOX", "Bill"): ["m1", "m2", "m3", "m4", "m5"],
                                            ("add_label", "INBOX", "Action"): ["m4"],
                                            ("flag", "INBOX", FLAGGED): ["m4"]})
        self.assertEqual([r["trusted"] for r in rows], [False, False, False, True, False])

    def test_surface_moves_open_mail_back_to_inbox_last_but_never_from_archive_or_on_dmarc_failure(self):
        records = [record("m1", "teacher@school.example", "2026-10-01", mailbox="Folders/School", dmarc="none"),
                   record("m2", "teacher@school.example", "2026-10-01", mailbox="Folders/School", seen=True),
                   record("m3", "teacher@school.example", "2026-03-01", mailbox="Folders/School"),
                   record("m4", "teacher@school.example", "2026-10-01", mailbox="Folders/School", spam_action="spam"),
                   record("m5", "teacher@school.example", "2026-10-01", mailbox="Folders/School", dmarc="fail"),
                   record("m6", "teacher@school.example", "2026-10-01", mailbox="Archive")]
        actions, _ = plan(records)
        self.assertNotIn("move_messages", {a["type"] for a in actions})
        actions, _ = plan(records, surface=True)
        self.assertEqual([a for a in actions if a["type"] == "move_messages"],
                         [actions[-1]])
        self.assertEqual(changes(actions)[("move_messages", "Folders/School", "INBOX")], ["m1"])
        self.assertEqual(changes(actions)[("add_label", "Folders/School", "Kids")], ["m1", "m2", "m3", "m4", "m5"])

    def test_folder_only_rule_shadows_a_later_label_rule(self):
        actions, rows = plan([record("m1", "robot@example.com", "2026-10-01"),
                              record("m2", "other@example.com", "2026-10-01")])
        self.assertEqual(changes(actions), {("add_label", "INBOX", "Bill"): ["m2"]})
        self.assertEqual([r["record"]["internal_id"] for r in rows], ["m2"])

    def test_labels_and_stars_already_present_are_not_planned(self):
        actions, rows = plan([record("m1", "billing@example.com", "2026-10-01"),
                              record("m1", "billing@example.com", "2026-10-01", mailbox="Labels/Bill", uid=50),
                              record("m1", "billing@example.com", "2026-10-01", mailbox="Starred", uid=60)])
        self.assertEqual(changes(actions), {("add_label", "INBOX", "Action"): ["m1"]})
        self.assertFalse(rows[0]["star"])

    def test_one_message_in_two_folders_is_planned_once(self):
        actions, rows = plan([record("m1", "billing@example.com", "2026-10-01"),
                              record("m1", "billing@example.com", "2026-10-01", mailbox="Archive", uid=9)])
        self.assertEqual(len(rows), 1)
        self.assertEqual(changes(actions)[("add_label", "INBOX", "Bill")], ["m1"])

    def test_skips_protected_mailboxes_labels_own_mail_and_mail_before_since(self):
        actions, rows = plan([record("m1", "billing@example.com", "2026-10-01", mailbox="Trash"),
                              record("m2", "billing@example.com", "2026-10-01", mailbox="Labels/Action"),
                              record("m3", "billing@example.com", "2025-12-31"),
                              record("m4", "billing@example.com", "2026-10-01")], own={"billing@example.com"})
        self.assertEqual(actions, [])
        self.assertEqual([(r["record"]["internal_id"], r["skip"]) for r in rows], [("m4", "own address")])

    def test_own_addresses_come_from_sent(self):
        records = [record("s1", "me@example.com", "2026-01-02", mailbox="Sent"),
                   record("s2", "me@example.com", "2026-01-03", mailbox="Sent"),
                   record("s3", "once@example.com", "2026-01-03", mailbox="Sent")]
        self.assertEqual(mail_rules.own_addresses(records), {"me@example.com"})

    def test_missing_targets_need_create_and_come_first(self):
        mailboxes = MAILBOXES - {"Labels/Kids", "Folders/Work"}
        with self.assertRaisesRegex(ValueError, r"labels \['Kids'\], folders \['Work'\]"):
            plan([record("m1", "billing@example.com", "2026-10-01")], mailboxes)
        actions, _ = plan([record("m1", "teacher@school.example", "2026-10-01")], mailboxes, create=True)
        self.assertEqual(actions[:2], [{"type": "create_folder", "path": "Work"},
                                       {"type": "create_label", "name": "Kids"}])
        problems = mail_apply.Checker(mailboxes).check_plan(
            {"plan_id": "t-retro", "created": "2026-10-28T00:00:00", "snapshot": "x", "actions": actions})
        self.assertEqual(problems, [])

    def test_label_existing_in_another_case_is_refused(self):
        with self.assertRaisesRegex(ValueError, "different case"):
            mail_rules.missing_targets([{"name": "r", "from": ["a@b.c"], "labels": ["kids"]}], MAILBOXES)

    def test_label_named_like_a_top_level_folder_is_refused(self):
        with self.assertRaisesRegex(ValueError, "share a name"):
            mail_rules.missing_targets([{"name": "r", "from": ["a@b.c"], "labels": ["Work"]}], MAILBOXES)
        # Nested folders may share a label's name.
        self.assertEqual(mail_rules.missing_targets(
            [{"name": "r", "from": ["a@b.c"], "folder": "Finance/Bill"}], MAILBOXES), ([], ["Finance/Bill"]))

    def test_old_snapshot_is_refused(self):
        old = record("m1", "billing@example.com", "2026-10-01")
        del old["dmarc"]
        with self.assertRaisesRegex(ValueError, "retake the snapshot"):
            plan([old])

    def test_plan_passes_the_apply_check(self):
        actions, _ = plan([record("m2", "billing@example.com", "2026-10-02"),
                           record("m1", "billing@example.com", "2026-10-01"),
                           record("m3", "news@weak.example", "2026-03-01", mailbox="Archive")])
        problems = mail_apply.Checker(MAILBOXES).check_plan(
            {"plan_id": "t-retro", "created": "2026-10-28T00:00:00", "snapshot": "x", "actions": actions})
        self.assertEqual(problems, [])
        self.assertEqual(changes(actions)[("flag", "INBOX", FLAGGED)], ["m1", "m2"])

    def test_summary_lists_every_message_and_why_nothing_happens(self):
        star_only = [{"name": "star", "from": ["vip@example.com"], "labels": ["Action"], "star": True}]
        actions, rows = mail_rules.retro_plan(
            RULES[:1] + star_only, [record("m1", "billing@example.com", "2026-10-01"),
                                    record("m2", "billing@example.com", "2026-03-01"),
                                    record("m3", "vip@example.com", "2026-03-01"),
                                    record("m4", "vip@example.com", "2026-10-02", dmarc="none")],
            MAILBOXES, SINCE, OPEN_SINCE, {"Action"})
        text = mail_rules.retro_summary({"plan_id": "t", "snapshot": "s", "actions": actions}, rows, SINCE, OPEN_SINCE)
        self.assertIn("- messages matched: 4 (2 open)", text)
        self.assertIn("| 2026-10-01 | unread | billing@example.com | Invoice | INBOX | bills | +Action +Bill ★ |", text)
        self.assertIn("| 2026-03-01 | unread | billing@example.com | Invoice | INBOX | bills | +Bill |", text)
        self.assertIn("- nothing to do, not open; its rule only adds open labels or a star: 1", text)
        self.assertIn("- nothing to do, open, but no sender proof (DMARC pass, no spam or phishing score): 1", text)


if __name__ == "__main__":
    unittest.main()
