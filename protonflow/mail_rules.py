"""Mail sorting rules: test them against a snapshot, compile them to Sieve.

Rules live in <profile dir>/mail-rules.toml (personal, git-ignored). Conditions
in a rule must all hold; a list matches if any entry does. The first matching
rule wins, mirroring the `stop` in the generated script.

    python -m protonflow.mail_rules test [--since YYYY-MM-DD]
    python -m protonflow.mail_rules sieve

Rule keys:
  name             label for reports and the Sieve comment (required)
  from             sender addresses; "@example.com" also matches subdomains
  sender_name_not  sender display name contains none of these, e.g. "[bot]"
  subject          subject contains any of these (case-insensitive)
  subject_not      subject contains none of these
  recipient        To/Cc address matches any of these globs (* and ?)
  bulk             true: has List-Unsubscribe or List-Id; false: has neither
  labels           labels to add
  folder           "inbox", "archive" or a folder path such as "Work/Project"
  star             true to star the message

Safety: the generated script skips spam (Proton's own guard), senders on the
Block List and mail from your own addresses. Starring or moving to INBOX
should be reserved for rules with a `from` condition, since subject-only
rules also match phishing.
"""
import argparse
import collections
import datetime as dt
import fnmatch
import hashlib
import json
import pathlib
import sys
import tomllib

from . import config

CONDITIONS = ("from", "sender_name_not", "subject", "subject_not", "recipient", "bulk")
ACTIONS = ("labels", "folder", "star")
INCOMING_KINDS = ("system", "folder")
NOT_INCOMING = ("Sent", "Drafts")

# Proton prepends this to every generated filter so filters never act on spam.
SIEVE_HEADER = """\
require ["include", "environment", "variables", "relational", "comparator-i;ascii-numeric", "spamtest"];
require ["fileinto", "imap4flags", "extlists"];

# Generated: Do not run this script on spam messages
if allof (environment :matches "vnd.proton.spam-threshold" "*",
          spamtest :value "ge" :comparator "i;ascii-numeric" "${1}") {
    return;
}

# Skip senders on the Block List and mail from my own addresses.
if header :list "from" ":incomingdefaults:spam" {
    return;
}
if header :list "from" ":addrbook:myself" {
    return;
}
"""


def rules_path():
    return config.PROFILE_DIR / "mail-rules.toml"


def load_rules(path):
    """Return (rules, report settings) from the rules file."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    rules = data.get("rule", [])
    for i, rule in enumerate(rules, 1):
        name = rule.get("name") or f"#{i}"
        unknown = set(rule) - {"name", *CONDITIONS, *ACTIONS}
        if unknown:
            raise ValueError(f"rule {name}: unknown keys {sorted(unknown)}")
        if not any(k in rule for k in ("from", "subject", "recipient")):
            raise ValueError(f"rule {name}: needs from, subject or recipient")
        if not any(k in rule for k in ACTIONS):
            raise ValueError(f"rule {name}: has no action")
    return rules, data.get("report", {})


# --- Matching (mirrors the Sieve tests below) ---------------------------------

def _sender_matches(sender, entry):
    if entry.startswith("@"):
        domain, wanted = sender.rpartition("@")[2], entry[1:]
        return domain == wanted or domain.endswith("." + wanted)
    return sender == entry


def matches(rule, msg):
    sender = (msg["from_addr"] or "").lower()
    subject = (msg["subject"] or "").casefold()
    if "from" in rule and not any(_sender_matches(sender, e.lower()) for e in rule["from"]):
        return False
    sender_name = (msg.get("from_name") or "").casefold()
    if "sender_name_not" in rule and any(s.casefold() in sender_name for s in rule["sender_name_not"]):
        return False
    if "subject" in rule and not any(s.casefold() in subject for s in rule["subject"]):
        return False
    if "subject_not" in rule and any(s.casefold() in subject for s in rule["subject_not"]):
        return False
    if "recipient" in rule:
        recipients = msg["to"] + msg["cc"]
        if not any(fnmatch.fnmatchcase(a, p.lower()) for a in recipients for p in rule["recipient"]):
            return False
    if "bulk" in rule and msg["bulk"] != rule["bulk"]:
        return False
    return True


def first_match(rules, msg):
    return next((r for r in rules if matches(r, msg)), None)


# --- Sieve --------------------------------------------------------------------

def _q(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _qlist(values):
    return "[" + ", ".join(_q(v) for v in values) + "]"


def _sender_keys(entries):
    keys = []
    for entry in entries:
        if entry.startswith("@"):
            keys += [f"*@{entry[1:]}", f"*.{entry[1:]}"]
        else:
            keys.append(entry.replace("*", "\\*").replace("?", "\\?"))
    return keys


def _tests(rule):
    cmp = ':comparator "i;unicode-casemap"'
    tests = []
    if "from" in rule:
        tests.append(f'address :all {cmp} :matches "From" {_qlist(_sender_keys(rule["from"]))}')
    if "sender_name_not" in rule:
        tests.append(f'not header {cmp} :contains "From" {_qlist(rule["sender_name_not"])}')
    if "subject" in rule:
        tests.append(f'header {cmp} :contains "Subject" {_qlist(rule["subject"])}')
    if "subject_not" in rule:
        tests.append(f'not header {cmp} :contains "Subject" {_qlist(rule["subject_not"])}')
    if "recipient" in rule:
        tests.append(f'address :all {cmp} :matches ["To", "Cc"] {_qlist(rule["recipient"])}')
    if rule.get("bulk") is True:
        tests.append('anyof (exists "List-Unsubscribe", exists "List-Id")')
    elif rule.get("bulk") is False:
        tests.append('not anyof (exists "List-Unsubscribe", exists "List-Id")')
    return tests


def to_sieve(rules, source_hash):
    out = [SIEVE_HEADER,
           f"# Generated by protonflow.mail_rules from rules sha256 {source_hash[:16]}.",
           "# Do not edit here: change the rules file and regenerate.", ""]
    for rule in rules:
        tests = _tests(rule)
        cond = tests[0] if len(tests) == 1 else "allof (" + ",\n          ".join(tests) + ")"
        out.append(f"# {rule['name']}")
        out.append(f"if {cond} {{")
        # Same order as Proton's generator: labels, folder, then flag + keep.
        for label in rule.get("labels", []):
            out.append(f"    fileinto {_q(label)};")
        if rule.get("folder"):
            out.append(f"    fileinto {_q(rule['folder'])};")
        if rule.get("star"):
            out.append('    addflag "\\\\Flagged";')
            out.append("    keep;")
        # return ends this filter only; filters added after it still run.
        out.append("    return;")
        out.append("}")
        out.append("")
    return "\n".join(out)


# --- Commands -----------------------------------------------------------------

def _load_snapshot(snapshot):
    with open(snapshot / "headers.jsonl", encoding="utf-8") as fh:
        records = [json.loads(line) for line in fh]
    seen, unique = set(), []
    for r in records:
        if r["kind"] not in INCOMING_KINDS or r["mailbox"] in NOT_INCOMING:
            continue
        # A message can sit in two folders (e.g. sent to self); count it once.
        key = r["message_id"] or (r["mailbox"], r["uid"])
        if key not in seen:
            seen.add(key)
            unique.append(r)
    return unique


def _short(mailbox):
    return mailbox.removeprefix("Folders/")


def report(rules, settings, messages, since):
    period = [m for m in messages if (m["date"] or "") >= since]
    months = max(1, (dt.date.today() - dt.date.fromisoformat(since)).days / 30.44)
    hits = collections.defaultdict(list)
    unstarred = []
    for m in period:
        rule = first_match(rules, m)
        if rule:
            hits[rule["name"]].append(m)
        if not (rule and rule.get("star")):
            unstarred.append(m)

    out = [f"# Rules dry run — {len(rules)} rules, mail since {since} ({len(period)} msgs)", "",
           "Read-only: shows what the rules *would* do to new mail like this.", "",
           "| # | rule | matches | per month | unread now | where it is now | actions |",
           "|--:|---|--:|--:|--:|---|---|"]
    for i, rule in enumerate(rules, 1):
        msgs = hits.get(rule["name"], [])
        where = ", ".join(f"{_short(k)} {v}" for k, v in collections.Counter(m["mailbox"] for m in msgs).most_common(3))
        acts = " ".join([*(f"+{l}" for l in rule.get("labels", [])),
                         *([f"→{rule['folder']}"] if rule.get("folder") else []),
                         *(["★"] if rule.get("star") else [])])
        out.append(f"| {i} | {rule['name']} | {len(msgs)} | {len(msgs) / months:.1f} "
                   f"| {sum(not m['seen'] for m in msgs)} | {where} | {acts} |")

    starred = [m for r in rules if r.get("star") for m in hits.get(r["name"], [])]
    unverified = [r for r in rules if (r.get("star") or r.get("folder") == "inbox") and "from" not in r]
    out += ["", f"**Starred (action list): {len(starred)} msgs ≈ {len(starred) / months:.1f} per month.**", ""]
    if unverified:
        out += ["**Warning:** these rules star or move to INBOX without a `from` condition, so phishing "
                "can match them: " + ", ".join(r["name"] for r in unverified), ""]
    out += ["## Samples (most recent first)", ""]
    for rule in rules:
        msgs = sorted(hits.get(rule["name"], []), key=lambda m: m["date"], reverse=True)
        if not msgs:
            continue
        out.append(f"### {rule['name']}")
        out += [f"- {m['date'][:10]} {'' if m['seen'] else '(unread) '}{m['from_addr']} — {(m['subject'] or '')[:90]}"
                for m in msgs[:8]]
        out.append("")

    keywords = [k.casefold() for k in settings.get("gap_keywords", [])]
    if keywords:
        gaps = sorted((m for m in unstarred if not m["bulk"] and m["mailbox"] not in ("Spam", "Trash")
                       and any(k in (m["subject"] or "").casefold() for k in keywords)),
                      key=lambda m: m["date"], reverse=True)
        out += [f"## Possible gaps: {len(gaps)} non-bulk msgs with gap keywords, not starred", ""]
        out += [f"- {m['date'][:10]} {m['from_addr']} — {(m['subject'] or '')[:90]}" for m in gaps[:40]]
        out.append("")
    return "\n".join(out) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["test", "sieve"])
    parser.add_argument("--rules", type=pathlib.Path, default=rules_path())
    parser.add_argument("--snapshot", type=pathlib.Path, help="snapshot dir (default: latest)")
    parser.add_argument("--since", default=(dt.date.today() - dt.timedelta(days=365)).isoformat())
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    source = args.rules.read_bytes()
    source_hash = hashlib.sha256(source).hexdigest()
    rules, settings = load_rules(args.rules)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")

    if args.command == "test":
        snapshot = args.snapshot or max((config.DATA_DIR / "snapshots").iterdir())
        text = report(rules, settings, _load_snapshot(snapshot), args.since)
        out = config.DATA_DIR / "reports" / f"rules-{stamp}.md"
    else:
        text = to_sieve(rules, source_hash)
        out = config.DATA_DIR / "sieve" / f"filters-{stamp}.sieve"
    out.parent.mkdir(parents=True, exist_ok=True)
    # LF only, so the file's sha256 equals the printed one on every OS.
    out.write_text(text, encoding="utf-8", newline="\n")
    print(f"{args.command}: {out}")
    if args.command == "sieve":
        print(f"sha256: {hashlib.sha256(text.encode('utf-8')).hexdigest()}  ({len(rules)} rules, {len(text)} bytes)")


if __name__ == "__main__":
    main()
