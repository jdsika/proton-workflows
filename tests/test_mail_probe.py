"""Tests for protonflow.mail_probe: does the filter do what the rules intend?"""
import unittest

from protonflow import mail_probe

RULES = [
    {"name": "kids", "from": ["@school.example"], "labels": ["Kids"], "folder": "inbox"},
    {"name": "bills", "from": ["billing@example.com"], "labels": ["Action", "Bill"], "folder": "inbox", "star": True},
    {"name": "circulars", "from": ["club@example.org"], "labels": ["Club"], "folder": "Club/News"},
]
SINCE = "2026-10-29T00:00:00+00:00"


def record(internal_id, sender, mailbox="INBOX", seen=False, received="2026-10-29T08:00:00+00:00"):
    kind = "label" if mailbox.startswith("Labels/") else "folder" if mailbox.startswith("Folders/") else (
        "virtual" if mailbox == "Starred" else "system")
    return {"internal_id": internal_id, "message_id": f"<{internal_id}@x>", "from_addr": sender, "from_name": None,
            "subject": "Hi", "to": [], "cc": [], "bulk": False, "mailbox": mailbox, "kind": kind, "uid": 1,
            "seen": seen, "received": received}


def verdicts(results):
    return {x["record"]["internal_id"]: [(what, ok) for what, ok, _ in x["checks"]] for x in results}


class ProbeTest(unittest.TestCase):
    def test_intent_met(self):
        records = [record("a", "teacher@school.example"), record("a", "teacher@school.example", "Labels/Kids"),
                   record("b", "billing@example.com"), record("b", "billing@example.com", "Labels/Action"),
                   record("b", "billing@example.com", "Labels/Bill"), record("b", "billing@example.com", "Starred"),
                   record("c", "club@example.org", "Folders/Club/News"),
                   record("c", "club@example.org", "Labels/Club")]
        results = mail_probe.probe(RULES, records, SINCE)
        self.assertTrue(all(ok for x in results for _, ok, _ in x["checks"]))
        self.assertEqual(len(results), 3)

    def test_unread_mail_filed_away_by_an_old_filter_fails(self):
        results = mail_probe.probe(RULES, [record("a", "teacher@school.example", "Folders/Kindergarten")], SINCE)
        self.assertEqual(verdicts(results), {"a": [("folder", False), ("label Kids", False)]})
        text, failed = mail_probe.report(results, SINCE, "snap")
        self.assertEqual(failed, 1)
        self.assertIn("in Folders/Kindergarten, intended INBOX", text)

    def test_read_or_archived_mail_is_only_a_question(self):
        results = mail_probe.probe(RULES, [record("a", "billing@example.com", "Archive", seen=True),
                                           record("b", "club@example.org", "INBOX", seen=True)], SINCE)
        self.assertEqual(verdicts(results), {
            "a": [("folder", None), ("label Action", None), ("label Bill", None), ("star", None)],
            "b": [("folder", None), ("label Club", None)]})
        self.assertEqual(mail_probe.report(results, SINCE, "snap")[1], 0)

    def test_unstarred_unread_mail_fails(self):
        records = [record("b", "billing@example.com"), record("b", "billing@example.com", "Labels/Action"),
                   record("b", "billing@example.com", "Labels/Bill")]
        self.assertEqual(verdicts(mail_probe.probe(RULES, records, SINCE))["b"][-1], ("star", False))

    def test_phishing_score_explains_a_failure_and_unmatched_mail_is_listed(self):
        failing = record("a", "teacher@school.example", "Folders/Kindergarten")
        failing["spam_score"] = 101
        unmatched = []
        results = mail_probe.probe(RULES, [failing, record("x", "nobody@example.net")], SINCE, unmatched=unmatched)
        self.assertEqual(verdicts(results)["a"][0], ("spam guard", None))
        self.assertEqual([r["internal_id"] for r in unmatched], ["x"])
        text, _ = mail_probe.report(results, SINCE, "snap", unmatched)
        self.assertIn("the filter may have skipped it", text)
        self.assertIn("| nobody@example.net | Hi |", text)

    def test_not_judged_before_since_own_spam_trash_and_unmatched(self):
        records = [record("a", "teacher@school.example", received="2026-10-28T23:59:59+00:00"),
                   record("b", "me@example.com"), record("c", "teacher@school.example", "Spam"),
                   record("d", "teacher@school.example", "Trash"), record("e", "billing@example.com")]
        records[1]["from_addr"] = "billing@example.com"
        self.assertEqual(mail_probe.probe(RULES, records[:4], SINCE, own={"billing@example.com"}), [])
        self.assertEqual(mail_probe.probe(RULES, [record("x", "nobody@example.net")], SINCE), [])


if __name__ == "__main__":
    unittest.main()
