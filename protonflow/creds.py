"""Credential lookup through Proton Pass (`pass-cli`).

Two ways to run pass-cli, chosen in .env:

- Your own session (default): log in once with `pass-cli login`.
- An isolated agent session: set PROTON_PASS_SESSION_DIR to a directory of its
  own and PROTONFLOW_PASS_TOKEN_COMMAND to a command that prints a personal
  access token (e.g. from `pass-cli agent create`). When `pass-cli info` fails
  in that directory, the tool logs in with the token. Your own session is
  never touched.

Every call sets PROTON_PASS_AGENT_REASON. Secret values stay in memory only.
"""
import json
import os
import pathlib
import shutil
import subprocess

from . import config


def _env(reason):
    env = {**os.environ, "PROTON_PASS_AGENT_REASON": reason, "PROTON_PASS_NO_UPDATE_CHECK": "true"}
    env.pop("PROTON_PASS_PERSONAL_ACCESS_TOKEN", None)
    if env.get("PROTON_PASS_SESSION_DIR"):
        env["PROTON_PASS_SESSION_DIR"] = str(pathlib.Path(env["PROTON_PASS_SESSION_DIR"]).expanduser())
    return env


def pass_cli():
    """Path of the pass-cli executable, or raise with an install hint."""
    found = shutil.which(os.path.expanduser(config.PASS_CLI))
    if not found:
        raise RuntimeError(f"pass-cli not found ({config.PASS_CLI!r}): install it from "
                           "https://protonpass.github.io/pass-cli/ or set PROTONFLOW_PASS_CLI in .env")
    return found


def _run(args, env, check=True):
    result = subprocess.run([pass_cli(), *args], capture_output=True, env=env)
    if check and result.returncode != 0:
        raise RuntimeError("pass-cli " + " ".join(args[:2]) + " failed: "
                           + result.stderr.decode("utf-8", "replace").strip())
    return result


def _token():
    result = subprocess.run(config.PASS_TOKEN_COMMAND, shell=True, capture_output=True)
    token = result.stdout.decode("utf-8-sig", "replace").strip()
    if result.returncode != 0 or not token:
        raise RuntimeError("PROTONFLOW_PASS_TOKEN_COMMAND failed or printed nothing: "
                           + result.stderr.decode("utf-8", "replace").strip())
    return token


def ensure_session(reason):
    """Check the pass-cli session; log the isolated agent session in if needed."""
    env = _env(reason)
    info = _run(["info"], env, check=False)
    if info.returncode == 0:
        return
    # Report pass-cli's own words: "not logged in" and "network error" need different fixes.
    said = info.stderr.decode("utf-8", "replace").strip() or info.stdout.decode("utf-8", "replace").strip()
    if not config.PASS_TOKEN_COMMAND:
        raise RuntimeError("pass-cli has no usable session (pass-cli info: "
                           f"{said or 'no output'}): run `pass-cli login`"
                           + (f" with PROTON_PASS_SESSION_DIR={env['PROTON_PASS_SESSION_DIR']}"
                              if env.get("PROTON_PASS_SESSION_DIR") else ""))
    if not env.get("PROTON_PASS_SESSION_DIR"):
        raise RuntimeError("PROTONFLOW_PASS_TOKEN_COMMAND needs PROTON_PASS_SESSION_DIR, "
                           "so the agent login never replaces your own session")
    token = _token()
    result = _run(["login"], {**env, "PROTON_PASS_PERSONAL_ACCESS_TOKEN": token}, check=False)
    if result.returncode != 0:
        error = result.stderr.decode("utf-8", "replace").replace(token, "[token]").strip()
        raise RuntimeError(f"pass-cli login with the access token failed: {error}")
    _run(["info"], env)


def run_pass(args, reason):
    """Run pass-cli with `args` and return its stdout as text."""
    ensure_session(reason)
    return _run(args, _env(reason)).stdout.decode("utf-8-sig")


def view_item(vault, title, reason):
    """Return the parsed `pass-cli item view` JSON for one item."""
    args = ["item", "view", "--vault-name", vault, "--item-title", title, "--output", "json"]
    return json.loads(run_pass(args, reason))


def custom_section(item, section_name):
    """Return {field name: value} for one section of a custom item."""
    sections = item["item"]["content"]["content"]["Custom"]["sections"]
    section = next((s for s in sections if s["section_name"] == section_name), None)
    if section is None:
        raise RuntimeError(f"Pass item has no section {section_name!r} (see .env.example)")
    return {
        f["name"]: f["content"].get("Hidden", f["content"].get("Text"))
        for f in section["section_fields"]
    }


def bridge_imap(reason):
    """IMAP settings for Proton Mail Bridge: host, port, user, password, security."""
    item = view_item(config.require("PROTONFLOW_PASS_VAULT"), config.require("PROTONFLOW_BRIDGE_ITEM"), reason)
    fields = custom_section(item, "IMAP")
    missing = {"Hostname", "Port", "Username", "Password"} - {k for k, v in fields.items() if v}
    if missing:
        raise RuntimeError(f"Pass item section IMAP lacks {sorted(missing)} (see .env.example)")
    return {
        "host": fields["Hostname"],
        "port": int(fields["Port"]),
        "user": fields["Username"],
        "password": fields["Password"],
        "security": fields.get("Security"),
    }
