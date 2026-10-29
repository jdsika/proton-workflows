"""Tests for protonflow.mail_overview: the structure report."""
import unittest

from protonflow import mail_overview


class OverviewTest(unittest.TestCase):
    def test_rules_folders_and_labels(self):
        rules = [{"name": "Bill: card statement (Bank)", "from": ["a@bank.example", "b@bank.example"],
                  "subject": ["statement"], "labels": ["Action", "Bill"], "folder": "inbox", "star": True,
                  "history_folder": "Finance/Banking"},
                 {"name": "Home: shop", "from": ["@shop.example"], "folder": "Shopping"}]
        records = [{"mailbox": "Folders/Finance/Banking", "seen": False}, {"mailbox": "Labels/Bill", "seen": True},
                   {"mailbox": "INBOX", "seen": True}]
        mailboxes = ["INBOX", "Folders/Finance", "Folders/Finance/Banking", "Folders/Shopping", "Labels/Bill",
                     "Labels/Old"]
        text = mail_overview.overview(rules, "a" * 64, "b" * 64, mailboxes, records)
        self.assertIn("| 1 | Bill: card statement (Bank) | from: a@bank.example, b@bank.example; subject: statement "
                      "| +Action +Bill → inbox ★ (history → Finance/Banking) |", text)
        self.assertIn("  Banking", text)
        self.assertIn("| Bill | 1 | Bill |", text)
        self.assertIn("| Old | 0 | by hand / history |", text)


if __name__ == "__main__":
    unittest.main()
