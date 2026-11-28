"""Tests for protonflow.mail_snapshot: Proton's sender verdict and the arrival time."""
import unittest

from protonflow import mail_snapshot

AR = "Authentication-Results"


def headers(*lines):
    return ("\r\n".join(lines) + "\r\nFrom: a@example.org\r\n\r\n").encode()


class DmarcTest(unittest.TestCase):
    def parsed(self, *lines):
        return mail_snapshot.parse_headers(headers(*lines))

    def test_proton_pass_with_policy(self):
        r = self.parsed(f"{AR}: mail.protonmail.ch; dmarc=pass (p=quarantine dis=none)",
                        "\theader.from=example.org",
                        f"{AR}: mail.protonmail.ch; spf=pass smtp.mailfrom=example.org",
                        "X-Pm-Spamscore: 3", "X-Pm-Spam-Action: inbox")
        self.assertEqual((r["dmarc"], r["dmarc_policy"], r["spam_score"], r["spam_action"]),
                         ("pass", "quarantine", 3, "inbox"))

    def test_any_failure_wins_even_against_a_forged_pass(self):
        r = self.parsed(f"{AR}: mail.protonmail.ch; dmarc=fail (p=reject dis=none) header.from=example.org",
                        f"{AR}: mail.protonmail.ch; dmarc=pass")
        self.assertEqual((r["dmarc"], r["dmarc_policy"]), ("fail", "reject"))

    def test_results_from_other_servers_are_ignored(self):
        r = self.parsed(f"{AR}: evil.example; dmarc=pass (p=reject)",
                        f"{AR}: mail.protonmail.ch.evil.example; dmarc=pass")
        self.assertEqual((r["dmarc"], r["dmarc_policy"]), (None, None))

    def test_none_result_and_missing_headers(self):
        self.assertEqual(self.parsed(f"{AR}: mail.protonmail.ch; dmarc=none")["dmarc"], "none")
        r = self.parsed("Subject: x")
        self.assertEqual((r["dmarc"], r["spam_score"], r["spam_action"]), (None, None, None))

    def test_mixed_case_is_normalised(self):
        self.assertEqual(self.parsed(f"{AR}: Mail.ProtonMail.ch; DMARC=Pass")["dmarc"], "pass")


class ReceivedTest(unittest.TestCase):
    def test_internaldate_in_utc(self):
        meta = b'1 (UID 5 INTERNALDATE "28-Oct-2026 19:11:25 +0100" FLAGS (\\Seen)'
        self.assertEqual(mail_snapshot._received(meta), "2026-10-28T18:11:25+00:00")

    def test_missing_or_malformed(self):
        self.assertIsNone(mail_snapshot._received(b"1 (UID 5 FLAGS ())"))
        self.assertIsNone(mail_snapshot._received(b'1 (INTERNALDATE "yesterday")'))


if __name__ == "__main__":
    unittest.main()
