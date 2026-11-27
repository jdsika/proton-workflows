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
        with mock.patch.dict(os.environ, {}), mock.patch.object(cli, "BUILTINS", {"doctor": lambda argv: 0}):
            self.assertEqual(run("--env", ".env.work", "doctor")[0], 0)
            self.assertEqual(os.environ["PROTONFLOW_ENV"], ".env.work")
            run("--env=.env.other", "doctor")
            self.assertEqual(os.environ["PROTONFLOW_ENV"], ".env.other")

    def test_account_name(self):
        self.assertIsNone(cli._account_name(pathlib.Path(".env")))
        self.assertEqual(cli._account_name(pathlib.Path(".env.work")), "work")


class InitTests(unittest.TestCase):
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
            return mail_apply.cmd_approve(argparse.Namespace(file=self.plan),
                                          ask=lambda prompt: next(answers), interactive=interactive)

    def test_refuses_without_a_terminal(self):
        with self.assertRaises(PermissionError):
            self.approve([], interactive=False)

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
