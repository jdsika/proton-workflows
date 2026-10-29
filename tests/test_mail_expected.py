"""Tests for protonflow.mail_expected: recurring documents that should have arrived."""
import datetime as dt
import unittest

from protonflow import mail_expected

MONTHLY = {"name": "Card statement", "from": ["bank@example.com"], "subject": ["statement"], "every": "month",
           "due": 7}
YEARLY = {"name": "Tax certificate", "from": ["@kita.example"], "every": "year", "due": "02-28", "grace_days": 0}


def record(internal_id, sender, received, mailbox="INBOX", subject="Your statement", seen=True):
    kind = "virtual" if mailbox == "Starred" else "folder" if mailbox.startswith("Folders/") else "system"
    return {"internal_id": internal_id, "from_addr": sender, "from_name": None, "subject": subject, "to": [], "cc": [],
            "bulk": False, "mailbox": mailbox, "kind": kind, "uid": 1, "seen": seen, "date": received,
            "received": f"{received}T09:00:00+00:00"}


def statuses(result, name):
    return {key: status for key, _, status, _ in result[name]}


class ExpectedTest(unittest.TestCase):
    def test_monthly_arrived_missing_and_pending(self):
        records = [record("a", "bank@example.com", "2026-09-05"), record("b", "bank@example.com", "2026-08-30"),
                   record("c", "bank@example.com", "2026-06-04")]
        result = mail_expected.check([MONTHLY], records, dt.date(2026, 10, 9))
        s = statuses(result, "Card statement")
        self.assertEqual((s["2026-08"], s["2026-09"], s["2026-10"]), ("ARRIVED", "ARRIVED", "PENDING"))
        self.assertEqual(s["2026-07"], "MISSING")
        result = mail_expected.check([MONTHLY], records, dt.date(2026, 10, 11))
        self.assertEqual(statuses(result, "Card statement")["2026-10"], "MISSING")

    def test_other_senders_and_subjects_do_not_count(self):
        records = [record("a", "bank@example.com", "2026-10-02", subject="Cashback offer"),
                   record("b", "spoof@example.net", "2026-10-02")]
        result = mail_expected.check([MONTHLY], records, dt.date(2026, 10, 20))
        self.assertEqual(statuses(result, "Card statement")["2026-10"], "MISSING")

    def test_yearly_with_spam_only_copy_and_starred(self):
        records = [record("a", "office@kita.example", "2026-02-03", mailbox="Spam", subject="Bescheinigung"),
                   record("b", "office@kita.example", "2025-02-10", subject="Bescheinigung", seen=False),
                   record("b", "office@kita.example", "2025-02-10", mailbox="Starred"),
                   record("c", "office@kita.example", "2023-02-01", subject="Bescheinigung")]
        result = mail_expected.check([YEARLY], records, dt.date(2026, 3, 1))
        self.assertEqual(statuses(result, "Tax certificate"), {"2024": "MISSING", "2025": "ARRIVED", "2026": "ARRIVED?"})
        text, problems = mail_expected.report([YEARLY], result, dt.date(2026, 3, 1), "snap")
        self.assertEqual(problems, 2)
        self.assertIn("in Spam ⚠ (read): “Bescheinigung”", text)
        self.assertIn("2025-02-10 in INBOX (unread, starred): “Bescheinigung”", text)
        self.assertIn("2024, 2026 (ARRIVED?)", text)

    def test_periods_before_the_first_arrival_or_since_are_not_expected(self):
        records = [record("a", "bank@example.com", "2026-08-05")]
        s = statuses(mail_expected.check([MONTHLY], records, dt.date(2026, 10, 20)), "Card statement")
        self.assertEqual((s["2026-07"], s["2026-08"], s["2026-09"]), ("NOT EXPECTED", "ARRIVED", "MISSING"))
        s = statuses(mail_expected.check([{**MONTHLY, "since": "2026-06-01"}], records, dt.date(2026, 10, 20)),
                     "Card statement")
        self.assertEqual((s["2026-05"], s["2026-06"], s["2026-07"]), ("NOT EXPECTED", "MISSING", "MISSING"))
        s = statuses(mail_expected.check([MONTHLY], [], dt.date(2026, 10, 20)), "Card statement")
        self.assertEqual(s["2025-11"], "MISSING")

    def test_subject_date_names_the_period(self):
        doc = {**MONTHLY, "subject_date": True}
        late = record("a", "bank@example.com", "2026-06-03", subject="Your statement of 07.05.2026 is ready")
        s = statuses(mail_expected.check([doc], [late], dt.date(2026, 6, 20)), "Card statement")
        self.assertEqual((s["2026-05"], s["2026-06"]), ("ARRIVED", "MISSING"))

    def test_due_day_clamped_to_month_end_and_validation(self):
        doc = {**MONTHLY, "due": 31}
        self.assertEqual(mail_expected.due_date(doc, 2026, 2), dt.date(2026, 2, 28))
        self.assertEqual(mail_expected.due_date({**YEARLY, "due": "02-29"}, 2026, 1), dt.date(2026, 2, 28))
        self.assertEqual(mail_expected.due_date({**YEARLY, "due": "02-29"}, 2028, 1), dt.date(2028, 2, 29))
        with self.assertRaises(ValueError):
            mail_expected.due_date({**MONTHLY, "due": 40}, 2026, 1)
        with self.assertRaises(ValueError):
            mail_expected.due_date({**YEARLY, "due": "13-01"}, 2026, 1)

    def test_a_loose_subject_matches_the_wrong_mail_and_subject_not_fixes_it(self):
        loose = {**MONTHLY, "subject": ["Rechnung"]}
        notice = record("a", "bank@example.com", "2026-09-03", subject="Bitte prüfen: bevorstehende Rechnungsstellung")
        self.assertEqual(statuses(mail_expected.check([loose], [notice], dt.date(2026, 9, 20)), "Card statement")["2026-09"],
                         "ARRIVED")
        strict = {**MONTHLY, "subject": ["Ihre Rechnung"], "subject_not": ["bevorstehende"]}
        self.assertEqual(statuses(mail_expected.check([strict], [notice], dt.date(2026, 9, 20)), "Card statement")["2026-09"],
                         "MISSING")

    def test_late_delivery_is_late_not_missing(self):
        records = [record("a", "bank@example.com", "2026-07-05"), record("b", "bank@example.com", "2026-09-01"),
                   record("c", "bank@example.com", "2026-09-05")]
        s = statuses(mail_expected.check([MONTHLY], records, dt.date(2026, 9, 20)), "Card statement")
        self.assertEqual((s["2026-07"], s["2026-08"], s["2026-09"]), ("ARRIVED", "LATE?", "ARRIVED"))

    def test_mid_month_since_and_until(self):
        records = [record("a", "bank@example.com", "2026-03-05")]
        doc = {**MONTHLY, "since": "2026-05-15", "until": "2026-08-31"}
        s = statuses(mail_expected.check([doc], records, dt.date(2026, 10, 20)), "Card statement")
        self.assertEqual((s["2026-05"], s["2026-06"], s["2026-08"], s["2026-09"]),
                         ("NOT EXPECTED", "MISSING", "MISSING", "NOT EXPECTED"))

    def test_load_rejects_unknown_keys_and_bad_cadence(self):
        import pathlib, tempfile
        path = pathlib.Path(tempfile.mkdtemp()) / "expected.toml"
        path.write_text('[[doc]]\nname = "x"\nfrom = ["a@b.c"]\nevery = "week"\ndue = 1\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "every must be"):
            mail_expected.load_expected(path)
        path.write_text('[[doc]]\nname = "x"\nfrom = ["a@b.c"]\nevery = "month"\ndue = 1\nlabels = ["X"]\n',
                        encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unknown keys"):
            mail_expected.load_expected(path)


if __name__ == "__main__":
    unittest.main()
