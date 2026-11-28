"""Overview of the mail structure: rules, folders and labels with counts (read-only).

    protonflow overview [--snapshot DIR] [--rules FILE]

Output: <data dir>/reports/overview-<timestamp>.md with
- every rule in filter order: area, name, conditions, actions;
- the folder tree with message counts (unread in parentheses);
- every label with its message count, and which rules set it.
"""
import argparse
import collections
import datetime as dt
import hashlib
import json
import pathlib
import sys

from . import config, mail_rules


def _conditions(rule):
    parts = []
    for key in mail_rules.CONDITIONS:
        if key not in rule:
            continue
        value = rule[key]
        if isinstance(value, list):
            shown = ", ".join(value[:4]) + (f" … (+{len(value) - 4})" if len(value) > 4 else "")
            value = shown
        parts.append(f"{key}: {value}")
    return "; ".join(parts).replace("|", "\\|")


def _actions(rule):
    parts = [f"+{l}" for l in rule.get("labels", [])]
    if rule.get("folder"):
        parts.append(f"→ {rule['folder']}")
    if rule.get("star"):
        parts.append("★")
    if rule.get("history_folder"):
        parts.append(f"(history → {rule['history_folder']})")
    return " ".join(parts)


def overview(rules, rules_hash, sieve_hash, mailboxes, records):
    counts, unread = collections.Counter(), collections.Counter()
    for r in records:
        counts[r["mailbox"]] += 1
        unread[r["mailbox"]] += not r["seen"]
    setters = collections.defaultdict(list)
    for rule in rules:
        for label in rule.get("labels", []):
            setters[label].append(rule["name"].split(":")[0])
    out = [f"# Mail structure, {dt.date.today()}", "",
           f"Rules sha256 `{rules_hash[:16]}…`, generated filter sha256 `{sieve_hash[:16]}…` "
           f"({len(rules)} rules, first match wins).", "",
           "## Rules (in filter order)", "", "| # | rule | conditions | actions |", "|--:|---|---|---|"]
    out += [f"| {i} | {r['name']} | {_conditions(r)} | {_actions(r)} |" for i, r in enumerate(rules, 1)]
    out += ["", "## Folders", "", "```"]
    names = sorted(n for n in mailboxes if n.startswith("Folders/"))
    for system in ("INBOX", "Archive", "Sent", "Drafts", "Spam", "Trash"):
        if system in mailboxes:
            out.append(f"{system:<48} {counts[system]:>7} ({unread[system]})")
    for name in names:
        path = name.removeprefix("Folders/")
        depth = path.count("/")
        out.append(f"{'  ' * depth + path.split('/')[-1]:<48} {counts[name]:>7} ({unread[name]})")
    out += ["```", "", "## Labels", "", "| label | messages | set by rules |", "|---|--:|---|"]
    for name in sorted(n for n in mailboxes if n.startswith("Labels/")):
        label = name.removeprefix("Labels/")
        areas = ", ".join(sorted(set(setters.get(label, [])))) or "by hand / history"
        out.append(f"| {label} | {counts[name]} | {areas} |")
    return "\n".join(out) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--snapshot", type=pathlib.Path, help="snapshot dir (default: latest)")
    parser.add_argument("--rules", type=pathlib.Path, default=mail_rules.rules_path())
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # not when stdout is captured
        sys.stdout.reconfigure(encoding="utf-8")
    snapshot = args.snapshot or config.latest_snapshot()
    source = args.rules.read_bytes()
    rules_hash = hashlib.sha256(source).hexdigest()
    rules, _ = mail_rules.load_rules(args.rules)
    sieve_hash = hashlib.sha256(mail_rules.to_sieve(rules, rules_hash).encode("utf-8")).hexdigest()
    mailboxes = [b["name"] for b in json.loads((snapshot / "mailboxes.json").read_text(encoding="utf-8"))
                 if b.get("selectable", True)]
    text = overview(rules, rules_hash, sieve_hash, mailboxes, mail_rules._load_records(snapshot))
    out = config.DATA_DIR / "reports" / f"overview-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8", newline="\n")
    print(f"overview: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
