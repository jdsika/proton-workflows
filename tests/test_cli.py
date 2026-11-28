"""Tests for the protonflow command line, the approve step and the Pass session handling."""
import argparse
import contextlib
import importlib
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from protonflow import cli, config, creds, mail_apply


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = cli.main(list(argv))
    return code, out.getvalue()


class DispatchTests(unittest.TestCase):
    def test_usage_lists_every_command(self):
        code, text = run()
        self.assertEqual(code, 0)
        for name in cli.COMMANDS:
            self.assertIn(name, text)

    def test_unknown_command(self):
        self.assertEqual(run("nonsense")[0], 2)

    def test_env_flag_sets_the_env_file(self):
        # cli reloads config for --env; reload it again once the environment is restored.
        self.addCleanup(importlib.reload, config)
        with mock.patch.dict(os.environ, {}), mock.patch.object(cli, "BUILTINS", {"doctor": lambda argv: 0}):
            self.assertEqual(run("--env", ".env.work", "doctor")[0], 0)
            self.assertEqual(os.environ["PROTONFLOW_ENV"], ".env.work")
            run("--env=.env.other", "doctor")
            self.assertEqual(os.environ["PROTONFLOW_ENV"], ".env.other")

    def test_env_after_the_command_and_unknown_env_files_are_refused(self):
        self.addCleanup(importlib.reload, config)
        self.assertEqual(run("doctor", "--env", ".env.work")[0], 2)
        with mock.patch.dict(os.environ, {}):
            self.assertEqual(run("--env", ".env.does-not-exist", "rules", "test")[0], 2)
        self.assertEqual(run("init", "extra")[0], 2)

    def test_account_name(self):
        self.assertIsNone(cli._account_name(pathlib.Path(".env")))
        self.assertEqual(cli._account_name(pathlib.Path(".env.work")), "work")


class SnapshotTests(unittest.TestCase):
    def test_latest_skips_an_interrupted_snapshot(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "snapshots" / "20260101-000000").mkdir(parents=True)
        (tmp / "snapshots" / "20260102-000000.partial").mkdir()
        with mock.patch.object(config, "DATA_DIR", tmp):
            self.assertEqual(config.latest_snapshot().name, "20260101-000000")


class ClearLabelsTests(unittest.TestCase):
    def record(self, mailbox, uid, internal_id, kind):
        return {"mailbox": mailbox, "kind": kind, "uid": uid, "uidvalidity": 7, "internal_id": internal_id,
                "message_id": f"<{internal_id}@example.com>"}

    def test_removes_the_label_and_remembers_the_folder(self):
        from protonflow import mail_labels
        records = [self.record("INBOX", 1, "a", "system"), self.record("Folders/Work", 4, "b", "folder"),
                   self.record("Labels/Imported", 10, "a", "label"), self.record("Labels/Imported", 11, "b", "label"),
                   self.record("Labels/Keep", 20, "a", "label")]
        boxes = {"INBOX", "Folders/Work", "Labels/Imported", "Labels/Keep"}
        actions, counts = mail_labels.clear_plan(records, boxes, ["Imported"], delete=True)
        self.assertEqual([a["type"] for a in actions], ["remove_label", "delete_empty_label"])
        self.assertEqual([(m["uid"], m["folder"]) for m in actions[0]["messages"]],
                         [(10, "INBOX"), (11, "Folders/Work")])
        self.assertEqual(sum(counts.values()), 2)

    def test_unknown_label_is_refused(self):
        from protonflow import mail_labels
        with self.assertRaises(ValueError):
            mail_labels.clear_plan([], {"INBOX"}, ["Nope"])


class InitTests(unittest.TestCase):
    def test_reserved_account_names_are_refused(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.addCleanup(importlib.reload, config)
        with mock.patch.dict(os.environ, {"PROTONFLOW_ENV": str(tmp / ".env.plans")}):
            importlib.reload(config)
            with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
                cli.cmd_init([])
        self.assertFalse((tmp / ".env.plans").exists())

    def test_second_account_gets_its_own_folders_and_item(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        env_file = tmp / ".env.work"
        # The real environment wins over the env file, which keeps this test out of the repo's folders.
        folders = {"PROTONFLOW_DATA_DIR": str(tmp / "data"), "PROTONFLOW_PROFILE_DIR": str(tmp / "profile")}
        with mock.patch.dict(os.environ, folders):
            self.addCleanup(importlib.reload, config)
            code, text = run("--env", str(env_file), "init")
            self.assertEqual(code, 0, text)
            self.assertEqual(run("--env", str(env_file), "init")[0], 0)
        text_env = env_file.read_text(encoding="utf-8")
        self.assertIn("PROTONFLOW_DATA_DIR=data/work", text_env)
        self.assertIn("PROTONFLOW_PROFILE_DIR=profile/work", text_env)
        self.assertIn("PROTONFLOW_BRIDGE_ITEM=Proton Mail Bridge (work)", text_env)
        self.assertEqual(sorted(p.name for p in (tmp / "profile").glob("*.toml")), ["expected.toml", "mail-rules.toml"])
        self.assertTrue((tmp / "data").is_dir())


class ApproveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.plan = self.tmp / "plan.json"
        self.plan.write_text('{"plan_id": "p", "created": "", "snapshot": "", '
                             '"actions": [{"type": "create_label", "name": "Waiting"}]}', encoding="utf-8")
        self.digest = mail_apply.bridge.plan_sha256(self.plan)

    def approve(self, answers, interactive=True):
        answers = iter(answers)
        with contextlib.redirect_stdout(io.StringIO()):
            return mail_apply.cmd_approve(argparse.Namespace(files=[self.plan], terminal=True),
                                          ask=lambda prompt: next(answers), interactive=interactive)

    def test_refuses_without_a_terminal(self):
        with self.assertRaises(PermissionError):
            self.approve([], interactive=False)

    def test_no_input_writes_nothing(self):
        def eof(prompt):
            raise EOFError
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(PermissionError):
            mail_apply.cmd_approve(argparse.Namespace(files=[self.plan], terminal=True), ask=eof,
                                   interactive=True)
        self.assertFalse(self.plan.with_name("plan.json.approved").exists())

    def test_window_is_used_and_falls_back_to_the_terminal(self):
        from protonflow import approval
        with mock.patch.object(approval, "approve_window", side_effect=lambda items: [items[0].approve("ok")]),                 contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mail_apply.cmd_approve(argparse.Namespace(files=[self.plan], terminal=False)), 0)
        self.assertEqual(mail_apply.bridge.verify_approval(self.plan), self.digest)
        self.plan.with_name("plan.json.approved").unlink()
        answers = iter([self.digest[:8], ""])
        with mock.patch.object(approval, "approve_window", side_effect=RuntimeError("no display")),                 contextlib.redirect_stdout(io.StringIO()):
            code = mail_apply.cmd_approve(argparse.Namespace(files=[self.plan], terminal=False),
                                          ask=lambda prompt: next(answers), interactive=True)
        self.assertEqual(code, 0)

    def test_a_file_changed_after_it_was_shown_is_not_approved(self):
        from protonflow import approval
        item = approval.Item(self.plan)
        self.plan.write_text(self.plan.read_text(encoding="utf-8").replace("Waiting", "Other"), encoding="utf-8")
        with self.assertRaises(PermissionError):
            item.approve()
        self.assertFalse(self.plan.with_name("plan.json.approved").exists())

    def test_explains_actions_and_undo_limits(self):
        from protonflow import approval
        actions = [{"type": "create_folder", "path": "IT"},
                   {"type": "remove_label", "label": "Imported", "messages": [
                       {"uid": 1, "folder": "INBOX"}, {"uid": 2, "folder": "Sent"}]},
                   {"type": "delete_empty_label", "name": "Imported"}]
        text = "\n".join(approval.explain(actions) + approval.undo_limits(actions))
        self.assertIn("Create the folders IT.", text)
        self.assertIn("Remove the label Imported from 2 messages (INBOX 1, Sent 1)", text)
        self.assertIn("cannot put the label Imported back on 1 messages in Sent", text)

    def write_rules(self, name="Bill: invoices (Example)"):
        rules = self.tmp / "mail-rules.toml"
        rules.write_text(f'[[rule]]\nname = "{name}"\nfrom = ["billing@example.com"]\nlabels = ["Bill"]\n'
                         'folder = "Finance"\n', encoding="utf-8", newline="\n")
        return rules

    def test_filter_is_explained_from_the_rules_and_approved_like_a_plan(self):
        import hashlib
        from protonflow import approval, mail_rules
        rules = self.write_rules()
        sieve = self.tmp / "filters.sieve"
        text = mail_rules.to_sieve(mail_rules.load_rules(rules)[0], hashlib.sha256(rules.read_bytes()).hexdigest())
        sieve.write_text(text, encoding="utf-8", newline="\n")
        with mock.patch.object(config, "PROFILE_DIR", self.tmp):
            item = approval.Item(sieve)
        self.assertTrue(item.approvable, item.problems)
        self.assertIn("from billing@example.com -> label Bill, folder Finance", item.text())
        self.assertIn("NO review file", item.text())
        item.approve()
        self.assertEqual(mail_apply.bridge.verify_approval(sieve), item.digest)

    def test_filter_that_differs_from_the_rules_is_not_approvable(self):
        from protonflow import approval
        self.write_rules()
        sieve = self.tmp / "filters.sieve"
        sieve.write_text('require ["fileinto"];\n# Bill: invoices (Example)\nif true { discard; }\n',
                         encoding="utf-8", newline="\n")
        with mock.patch.object(config, "PROFILE_DIR", self.tmp):
            item = approval.Item(sieve)
        self.assertFalse(item.approvable)
        self.assertIn("not the filter the current rules", item.text())

    def test_rule_texts_with_line_breaks_are_refused(self):
        from protonflow import mail_rules
        rules = self.write_rules(name="News\\nif true { discard; }\\n# News")
        with self.assertRaisesRegex(ValueError, "control character U\\+000A"):
            mail_rules.load_rules(rules)

    def test_rule_texts_allow_real_writing_but_no_bidi_controls(self):
        from protonflow import mail_rules
        for name in ("Bücher – Straße", "Dev 👩\u200d💻", "می\u200cخواهم"):  # umlauts, ZWJ emoji, ZWNJ
            mail_rules.load_rules(self.write_rules(name=name))
        with self.assertRaisesRegex(ValueError, "U\\+202E"):
            mail_rules.load_rules(self.write_rules(name="safe\u202eevil"))

    def test_rules_need_a_name(self):
        from protonflow import mail_rules
        rules = self.tmp / "mail-rules.toml"
        rules.write_text('[[rule]]\nfrom = ["a@example.com"]\nfolder = "X"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "needs a name"):
            mail_rules.load_rules(rules)

    def test_pass_item_without_input_stops_cleanly(self):
        with mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch("builtins.input", side_effect=EOFError), \
                mock.patch.object(config, "require", side_effect=lambda name: "x"), \
                mock.patch.object(creds, "ensure_session") as session, \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stop:
            cli.cmd_pass_item([])
        self.assertIn("no keyboard input", str(stop.exception.code))
        session.assert_not_called()

    def test_wrong_hash_writes_nothing(self):
        self.assertEqual(self.approve(["00000000"]), 1)
        self.assertFalse(self.plan.with_name("plan.json.approved").exists())

    def test_approval_binds_the_hash(self):
        self.assertEqual(self.approve([self.digest[:8].upper(), "after review"]), 0)
        self.assertEqual(mail_apply.bridge.verify_approval(self.plan), self.digest)


FAKE_PASS_CLI = r'''
import os, pathlib, sys
session = pathlib.Path(os.environ["PROTON_PASS_SESSION_DIR"]) / "logged-in"
cmd = sys.argv[1]
if cmd == "info":
    sys.exit(0 if session.exists() else 1)
if cmd == "login":
    if os.environ.get("PROTON_PASS_PERSONAL_ACCESS_TOKEN") != "pst_good::key":
        print("bad token pst_wrong::key", file=sys.stderr); sys.exit(1)
    session.parent.mkdir(parents=True, exist_ok=True); session.touch(); sys.exit(0)
if not os.environ.get("PROTON_PASS_AGENT_REASON"):
    sys.exit(3)
print('{"ok": true}')
'''


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        script = self.tmp / "fake_pass.py"
        script.write_text(FAKE_PASS_CLI, encoding="utf-8")
        self.patches = [mock.patch.object(creds, "pass_cli", lambda: sys.executable),
                        mock.patch.dict(os.environ, {"PROTON_PASS_SESSION_DIR": str(self.tmp / "session")})]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        real_run = subprocess.run

        def run_with_script(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd[0] == sys.executable:
                cmd = [sys.executable, str(script), *cmd[1:]]
            return real_run(cmd, *a, **kw)
        p = mock.patch.object(creds.subprocess, "run", run_with_script)
        p.start()
        self.addCleanup(p.stop)

    def token_command(self, token):
        return f'"{sys.executable}" -c "print(\'{token}\')"'

    def test_logs_in_with_the_token_and_passes_the_reason(self):
        with mock.patch.object(config, "PASS_TOKEN_COMMAND", self.token_command("pst_good::key")):
            self.assertEqual(creds.run_pass(["vault", "list"], "test reason").strip(), '{"ok": true}')
        self.assertTrue((self.tmp / "session" / "logged-in").exists())

    def test_failed_login_hides_the_token(self):
        with mock.patch.object(config, "PASS_TOKEN_COMMAND", self.token_command("pst_wrong::key")):
            with self.assertRaises(RuntimeError) as ctx:
                creds.run_pass(["vault", "list"], "test reason")
        self.assertNotIn("pst_wrong::key", str(ctx.exception))
        self.assertIn("[token]", str(ctx.exception))

    def test_without_token_command_asks_for_login(self):
        with mock.patch.object(config, "PASS_TOKEN_COMMAND", None):
            with self.assertRaisesRegex(RuntimeError, "pass-cli login"):
                creds.run_pass(["vault", "list"], "test reason")

    def test_token_needs_a_separate_session_dir(self):
        os.environ.pop("PROTON_PASS_SESSION_DIR")
        with mock.patch.object(config, "PASS_TOKEN_COMMAND", self.token_command("pst_good::key")), \
                mock.patch.object(creds, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 1, b"", b"")):
            with self.assertRaisesRegex(RuntimeError, "PROTON_PASS_SESSION_DIR"):
                creds.ensure_session("test reason")


if __name__ == "__main__":
    unittest.main()
