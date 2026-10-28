"""Credential lookup through Proton Pass.

Vault and item names come from .env (see config.py). pass-cli runs either
through a PowerShell helper (PROTONFLOW_PASS_HELPER, taking -PassArguments and
-Reason) or directly (PROTONFLOW_PASS_CLI) with your own logged-in session.
Secret values stay in memory only; never print them.
"""
import json
import os
import subprocess

from . import config


def _ps_quote(value):
    return "'" + value.replace("'", "''") + "'"


def _run_pass(args, reason):
    if config.PASS_HELPER:
        command = (
            "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
            f"& {_ps_quote(config.PASS_HELPER)} "
            f"-PassArguments @({','.join(_ps_quote(a) for a in args)}) "
            f"-Reason {_ps_quote(reason)}"
        )
        # Process-scoped bypass so the helper also runs where the machine
        # policy blocks scripts (e.g. when launched from Git Bash).
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command]
        env = None
    else:
        cmd = [config.PASS_CLI, *args]
        env = {**os.environ, "PROTON_PASS_AGENT_REASON": reason}
    result = subprocess.run(cmd, capture_output=True, env=env)
    if result.returncode != 0:
        # pass-cli and the helper never echo secrets on error.
        hint = "" if config.PASS_HELPER else " (is pass-cli logged in? run `pass-cli login`)"
        raise RuntimeError(
            f"Proton Pass command failed{hint}: " + result.stderr.decode("utf-8", "replace").strip()
        )
    return result.stdout.decode("utf-8-sig")


def view_item(vault, title, reason):
    """Return the parsed `pass-cli item view` JSON for one item."""
    args = ["item", "view", "--vault-name", vault, "--item-title", title, "--output", "json"]
    return json.loads(_run_pass(args, reason))


def custom_section(item, section_name):
    """Return {field name: value} for one section of a custom item."""
    sections = item["item"]["content"]["content"]["Custom"]["sections"]
    section = next(s for s in sections if s["section_name"] == section_name)
    return {
        f["name"]: f["content"].get("Hidden", f["content"].get("Text"))
        for f in section["section_fields"]
    }


def bridge_imap(reason):
    """IMAP settings for Proton Mail Bridge: host, port, user, password, security."""
    item = view_item(config.require("PROTONFLOW_PASS_VAULT"), config.require("PROTONFLOW_BRIDGE_ITEM"), reason)
    fields = custom_section(item, "IMAP")
    return {
        "host": fields["Hostname"],
        "port": int(fields["Port"]),
        "user": fields["Username"],
        "password": fields["Password"],
        "security": fields["Security"],
    }
