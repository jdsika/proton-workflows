"""protonflow: one command line for every tool, the same on macOS, Linux and Windows.

    protonflow [--env FILE] <command> [options]

`--env FILE` selects the account's settings (default `.env`), e.g.
`--env .env.work` for a second account. `protonflow <command> --help` shows
the options of a command.
"""
import getpass
import importlib
import json
import os
import pathlib
import platform
import shutil
import subprocess
import sys

COMMANDS = {
    # name: (module or None for built-ins, one-line help)
    "init": (None, "create the env file, profile and data folders for an account"),
    "pass-item": (None, "store this account's Bridge settings in Proton Pass (interactive)"),
    "doctor": (None, "check Python, pass-cli, the Pass item and the Bridge connection (read-only)"),
    "inventory": ("mail_inventory", "list folders and labels with counts (read-only)"),
    "snapshot": ("mail_snapshot", "save the headers of every mailbox to the data folder (read-only)"),
    "report": ("mail_report", "summarize a snapshot: senders, filing, labels"),
    "overview": ("mail_overview", "rules, folder tree and labels with counts"),
    "rules": ("mail_rules", "test | sieve | plan | refile: work with the sorting rules"),
    "labels": ("mail_labels", "clear: plan to take labels off all their messages (e.g. import leftovers)"),
    "probe": ("mail_probe", "does the installed filter do what the rules intend? (read-only)"),
    "expected": ("mail_expected", "did every recurring document arrive? (read-only)"),
    "plan": ("mail_apply", "check | approve | apply | undo: the write gate"),
}

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"


def usage():
    width = max(map(len, COMMANDS))
    lines = [__doc__.strip(), "", "commands:"]
    lines += [f"  {name:<{width}}  {text}" for name, (_, text) in COMMANDS.items()]
    return "\n".join(lines)


def _account_name(env_file):
    """'.env' -> None, '.env.work' -> 'work'."""
    suffix = env_file.name.removeprefix(".env").lstrip(".")
    return suffix or None


def cmd_init(argv):
    from . import config
    if argv and argv[0] in ("-h", "--help"):
        print("protonflow [--env FILE] init\n\nCreate the env file from .env.example (if missing), the profile "
              "folder with example rules, and the data folder. Never overwrites a file.")
        return 0
    env_file = config.ENV_FILE
    if env_file.exists():
        print(f"exists:  {env_file}")
    else:
        text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        account = _account_name(env_file)
        if account and account.lower() in ("plans", "snapshots", "journal"):
            # data/<account> would be mistaken for the default account's own folder.
            raise SystemExit(f"{env_file.name}: the account name {account!r} is reserved, choose another")
        if account:
            # Each line must be replaced: otherwise a second account would
            # silently share the first one's folders and Pass item.
            for old, new in (("PROTONFLOW_DATA_DIR=data", f"PROTONFLOW_DATA_DIR=data/{account}"),
                             ("PROTONFLOW_PROFILE_DIR=profile", f"PROTONFLOW_PROFILE_DIR=profile/{account}"),
                             ("PROTONFLOW_BRIDGE_ITEM=Proton Mail Bridge",
                              f"PROTONFLOW_BRIDGE_ITEM=Proton Mail Bridge ({account})")):
                if f"\n{old}\n" not in f"\n{text}":
                    raise SystemExit(f".env.example has no line {old!r}: update cmd_init together with it")
                text = text.replace(f"\n{old}\n", f"\n{new}\n")
        env_file.write_text(text, encoding="utf-8", newline="\n")
        print(f"created: {env_file}  <- edit the vault and item names")
    importlib.reload(config)
    for folder in (config.PROFILE_DIR, config.DATA_DIR):
        folder.mkdir(parents=True, exist_ok=True)
    for example in sorted((EXAMPLES / "profile").glob("*.toml")):
        target = config.PROFILE_DIR / example.name
        if target.exists():
            print(f"exists:  {target}")
        else:
            shutil.copyfile(example, target)
            print(f"created: {target}  <- example, replace with your own")
    print(f"data:    {config.DATA_DIR}")
    print("next:    protonflow" + _env_flag(env_file) + " pass-item, then protonflow" + _env_flag(env_file) + " doctor")
    return 0


def _env_flag(env_file):
    return "" if env_file.name == ".env" else f" --env {env_file.name}"


def cmd_pass_item(argv):
    from . import config, creds
    if argv and argv[0] in ("-h", "--help"):
        print("protonflow [--env FILE] pass-item\n\nAsk for the values Bridge shows under Settings -> your account "
              "-> Mailbox details and store them as a custom item (sections IMAP and SMTP) in the vault and under "
              "the title named in the env file. Run it yourself: it asks for the Bridge password.")
        return 0
    if not sys.stdin.isatty():
        raise SystemExit("pass-item asks for the Bridge password: run it yourself in a terminal")
    vault, title = config.require("PROTONFLOW_PASS_VAULT"), config.require("PROTONFLOW_BRIDGE_ITEM")
    print(f"Creating {title!r} in vault {vault!r}. Copy the values from Bridge -> Settings -> your account -> "
          "Mailbox details. Press Enter to accept [defaults].")

    def ask(prompt, default=""):
        return input(f"{prompt}{f' [{default}]' if default else ''}: ").strip() or default

    # isatty() is not enough: on Windows a null stdin (e.g. an agent's shell)
    # also counts as a terminal and only fails at the first read.
    try:
        host = ask("Hostname", "127.0.0.1")
        imap_port, smtp_port = ask("IMAP port", "1143"), ask("SMTP port", "1025")
        security = ask("Security", "STARTTLS")
        user = ask("Username (your Proton address)")
        password = getpass.getpass("Password (Bridge's mailbox password, not your Proton password): ")
    except EOFError:
        raise SystemExit("\npass-item got no keyboard input: run it yourself in a terminal window, "
                         "not through an agent's shell") from None
    if not (user and password):
        raise SystemExit("username and password are required")

    def section(name, port):
        return {"section_name": name, "fields": [
            {"field_name": "Hostname", "field_type": "text", "value": host},
            {"field_name": "Port", "field_type": "text", "value": port},
            {"field_name": "Username", "field_type": "text", "value": user},
            {"field_name": "Password", "field_type": "hidden", "value": password},
            {"field_name": "Security", "field_type": "text", "value": security}]}

    template = {"title": title, "note": "Proton Mail Bridge settings, used by protonflow.",
                "sections": [section("IMAP", imap_port), section("SMTP", smtp_port)], "extra_fields": []}
    reason = f"Create the Bridge settings item {title!r} for protonflow"
    creds.ensure_session(reason)
    result = subprocess.run([creds.pass_cli(), "item", "create", "custom", "--vault-name", vault, "--from-template", "-"],
                            input=json.dumps(template).encode("utf-8"), capture_output=True, env=creds._env(reason))
    if result.returncode != 0:
        raise SystemExit("pass-cli item create failed: " + result.stderr.decode("utf-8", "replace").strip())
    print(f"created {title!r} in {vault!r}. Next: protonflow{_env_flag(config.ENV_FILE)} doctor")
    return 0


def cmd_doctor(argv):
    from . import config
    if argv and argv[0] in ("-h", "--help"):
        print("protonflow [--env FILE] doctor\n\nRead-only checks of the whole chain, in order. Stops at the first "
              "failure and says what to do.")
        return 0
    from . import bridge, creds

    def ok(what, detail=""):
        print(f"  ok    {what}{f'  ({detail})' if detail else ''}")

    print(f"account settings: {config.ENV_FILE}")
    try:
        if sys.version_info < (3, 13):
            raise RuntimeError(f"Python 3.13 or newer is needed, this is {platform.python_version()}")
        ok("python", platform.python_version())
        if not config.ENV_FILE.is_file():
            raise RuntimeError(f"{config.ENV_FILE.name} not found: run `protonflow{_env_flag(config.ENV_FILE)} init`")
        ok("env file")
        ok("pass-cli", creds.pass_cli())
        creds.ensure_session("protonflow doctor: check the Proton Pass session")
        ok("pass-cli session", config.get("PROTON_PASS_SESSION_DIR", "your own session"))
        vault, title = config.require("PROTONFLOW_PASS_VAULT"), config.require("PROTONFLOW_BRIDGE_ITEM")
        cfg = creds.bridge_imap("protonflow doctor: read the Bridge IMAP settings to test the connection")
        ok("Pass item", f"{vault} / {title}, IMAP user {cfg['user']}")
        conn = bridge.connect("protonflow doctor: test the read-only Bridge connection")
        try:
            boxes = bridge.list_mailboxes(conn)
        finally:
            conn.logout()
        ok("Bridge IMAP", f"{cfg['host']}:{cfg['port']}, {len(boxes)} mailboxes, read-only")
    except (RuntimeError, OSError, ConnectionError) as exc:
        print(f"  FAIL  {exc}")
        if "No item found" in str(exc):
            print(f"        create it: protonflow{_env_flag(config.ENV_FILE)} pass-item")
        elif isinstance(exc, (ConnectionError, OSError)) and not isinstance(exc, FileNotFoundError):
            print("        is Proton Mail Bridge running and signed in to this account?")
        return 1
    except Exception as exc:  # e.g. a refused login or a malformed Pass item: a FAIL line, not a traceback
        print(f"  FAIL  {type(exc).__name__}: {exc}")
        print("        check the Bridge settings in the Pass item (host, port, user, password, security)")
        return 1
    for name in ("mail-rules.toml", "expected.toml"):
        path = config.PROFILE_DIR / name
        print(f"  {'ok' if path.is_file() else 'note':<5} profile {path}" + ("" if path.is_file() else " missing"))
    print(f"  ok    data folder {config.DATA_DIR}")
    return 0


BUILTINS = {"init": cmd_init, "pass-item": cmd_pass_item, "doctor": cmd_doctor}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if argv and argv[0].startswith("--env="):
        argv = ["--env", argv[0].split("=", 1)[1], *argv[1:]]
    if argv[:1] == ["--env"]:
        if len(argv) < 2:
            print("--env needs a file name, e.g. --env .env.work", file=sys.stderr)
            return 2
        os.environ["PROTONFLOW_ENV"] = argv[1]
        argv = argv[2:]
        if "protonflow.config" in sys.modules:
            importlib.reload(sys.modules["protonflow.config"])
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(usage())
        return 0
    command, rest = argv[0], argv[1:]
    if command not in COMMANDS:
        print(f"unknown command {command!r}\n\n{usage()}", file=sys.stderr)
        return 2
    if any(a == "--env" or a.startswith("--env=") for a in rest):
        print("--env goes before the command, e.g. protonflow --env .env.work doctor", file=sys.stderr)
        return 2
    asks_help = rest[:1] in (["-h"], ["--help"])
    if command not in ("init", "doctor") and not asks_help:
        from . import config
        if not config.ENV_FILE.is_file():
            # Never fall back to another account's (or default) folders.
            flag = _env_flag(config.ENV_FILE)
            print(f"settings file {config.ENV_FILE} not found: run `protonflow{flag} init` first, "
                  "or check the --env name", file=sys.stderr)
            return 2
    if command in BUILTINS:
        if rest and not asks_help:
            print(f"protonflow {command} takes no arguments (got {' '.join(rest)})", file=sys.stderr)
            return 2
        return BUILTINS[command](rest)
    sys.argv[0] = f"protonflow {command}"
    result = importlib.import_module(f"protonflow.{COMMANDS[command][0]}").main(rest)
    return result or 0


if __name__ == "__main__":
    sys.exit(main())
