"""Mail sorting rules: test them against a snapshot, compile them to Sieve.

Rules live in <profile dir>/mail-rules.toml (personal, git-ignored). Conditions
in a rule must all hold; a list matches if any entry does. The first matching
rule wins, mirroring the `return` in the generated script.

    protonflow rules test [--since YYYY-MM-DD]
    protonflow rules sieve
    protonflow rules plan [--since YYYY-MM-DD] [--open-since YYYY-MM-DD]
    protonflow rules refile --source MAILBOX [--source ...] --open-since YYYY-MM-DD

`plan` writes a write-gate plan (see docs/write-gate.md) that gives mail
already received the labels and stars the rules would give it today. Mail that
arrived from --since on gets its rule's type labels. Mail that is still *open*
(arrived from --open-since on, and still unread) also gets the open labels
(--open-label, default `Action`) and the star, but only when Proton recorded
a DMARC pass and neither a spam verdict nor its phishing score. With
--surface, open mail whose rule keeps it in INBOX is moved back to INBOX from
the folder an older filter put it in (never from Archive, never with a DMARC
failure); no other mail is moved (folders are re-filed by their own plans).
With --create-missing, labels and folders the rules name but the mailbox
lacks are created first; they are also written to `create.json`, a plan of
their own to apply before the filter that names them is saved. Mail from your
own addresses (senders seen in Sent, plus --own-address) is skipped, as the
filter does.

`refile` writes a plan that files the mail in the --source mailboxes where the
rules put it today (moves only). A rule with a home folder moves its mail
there. Mail whose rule keeps new mail in INBOX, mail no rule matches and your
own mail stay in INBOX only while open (starred, or unread and arrived from
--open-since on); otherwise it goes to the rule's `history_folder`, else to the
folder of the first home rule that also matches (a thread stays together),
else to Archive. A source other than INBOX and Archive is being dissolved, so
its leftover mail goes to Archive too; its unread recent mail returns to INBOX
unless the sender failed DMARC or Proton scored it as spam, and its stars
don't count (old filters often starred whole senders). Starred mail never leaves
INBOX, and Archive is never emptied into INBOX. Moves come in chunks of 1,000.

Rule keys:
  name             label for reports and the Sieve comment (required)
  from             sender addresses; "@example.com" also matches subdomains
  from_not         sender addresses that never match, same syntax as `from`
  sender_name_not  From header (name or address) contains none of these, e.g. "[bot]"
  subject          subject contains any of these (case-insensitive)
  subject_not      subject contains none of these
  recipient        To/Cc address matches any of these globs (* and ?)
  recipient_not    no To/Cc address matches any of these globs, e.g. mail for a
                   colleague that does not also go to you (Bcc is not visible)
  bulk             true: has List-Unsubscribe or List-Id; false: has neither
  labels           labels to add
  folder           "inbox", "archive" or a folder path such as "Work/Project"
  star             true to star the message
  history_folder   refile only: where old, handled mail of an INBOX rule goes
                   (default Archive); not part of the filter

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
import unicodedata

from . import bridge, config

CONDITIONS = ("from", "from_not", "sender_name_not", "subject", "subject_not", "recipient", "recipient_not",
              "bulk")
ACTIONS = ("labels", "folder", "star")
PLAN_ONLY = ("history_folder",)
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
        if not isinstance(rule.get("name"), str) or not rule["name"].strip():
            raise ValueError(f"rule {name}: needs a name")
        unknown = set(rule) - {"name", *CONDITIONS, *ACTIONS, *PLAN_ONLY}
        if unknown:
            raise ValueError(f"rule {name}: unknown keys {sorted(unknown)}")
        if not any(k in rule for k in ("from", "subject", "recipient")):
            raise ValueError(f"rule {name}: needs from, subject or recipient")
        if not any(k in rule for k in ACTIONS):
            raise ValueError(f"rule {name}: has no action")
        # Every text ends up in the Sieve script: a line break in a name
        # would start a new, unreviewed Sieve command.
        for key, value in rule.items():
            for text in value if isinstance(value, list) else [value]:
                bad = next((ch for ch in text if _unsafe(ch)), None) if isinstance(text, str) else None
                if bad is not None:
                    raise ValueError(f"rule {name}: {key} contains the control character U+{ord(bad):04X}")
    return rules, data.get("report", {})


# Line breaks would start new Sieve commands; bidi controls would reorder the
# text the owner reads in the approval window. Other format characters (zero
# width joiners in emoji, ZWNJ in Persian or Indic text) are fine.
_BIDI = frozenset(chr(c) for c in (0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)))


def _unsafe(ch):
    return unicodedata.category(ch) in ("Cc", "Zl", "Zp") or ch in _BIDI


def describe(rule):
    """One line in plain words: when the rule matches and what it does."""
    def some(values, n=3):
        values = list(values)
        return ", ".join(values[:n]) + (f" and {len(values) - n} more" if len(values) > n else "")

    when = []
    if "from" in rule:
        when.append(f"from {some(rule['from'])}")
    if "from_not" in rule:
        when.append(f"not from {some(rule['from_not'])}")
    if "sender_name_not" in rule:
        when.append(f"sender not containing {some(rule['sender_name_not'])}")
    if "subject" in rule:
        when.append(f"subject contains {some(repr(s) for s in rule['subject'])}")
    if "subject_not" in rule:
        when.append(f"subject without {some(repr(s) for s in rule['subject_not'])}")
    if "recipient" in rule:
        when.append(f"to/cc {some(rule['recipient'])}")
    if "recipient_not" in rule:
        when.append(f"not to/cc {some(rule['recipient_not'])}")
    if "bulk" in rule:
        when.append("mailing-list mail" if rule["bulk"] else "no mailing-list mail")
    does = [f"label {label}" for label in rule.get("labels", [])]
    if rule.get("folder"):
        does.append("stays in INBOX" if rule["folder"].lower() == "inbox" else f"folder {rule['folder']}")
    if rule.get("star"):
        does.append("starred")
    return f"{rule['name']}: when {'; '.join(when)} -> {', '.join(does)}"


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
    if "from_not" in rule and any(_sender_matches(sender, e.lower()) for e in rule["from_not"]):
        return False
    # Sieve's `header :contains "From"` sees the display name and the address.
    from_header = f"{msg.get('from_name') or ''} <{sender}>".casefold()
    if "sender_name_not" in rule and any(s.casefold() in from_header for s in rule["sender_name_not"]):
        return False
    if "subject" in rule and not any(s.casefold() in subject for s in rule["subject"]):
        return False
    if "subject_not" in rule and any(s.casefold() in subject for s in rule["subject_not"]):
        return False
    recipients = [a.lower() for a in msg["to"] + msg["cc"]]

    def recipient_hit(globs):
        # Sieve :matches knows only * and ?, so "[" is literal there too.
        patterns = [p.lower().replace("[", "[[]") for p in globs]
        return any(fnmatch.fnmatchcase(a, p) for a in recipients for p in patterns)

    if "recipient" in rule and not recipient_hit(rule["recipient"]):
        return False
    if "recipient_not" in rule and recipient_hit(rule["recipient_not"]):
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
    if "from_not" in rule:
        tests.append(f'not address :all {cmp} :matches "From" {_qlist(_sender_keys(rule["from_not"]))}')
    if "sender_name_not" in rule:
        tests.append(f'not header {cmp} :contains "From" {_qlist(rule["sender_name_not"])}')
    if "subject" in rule:
        tests.append(f'header {cmp} :contains "Subject" {_qlist(rule["subject"])}')
    if "subject_not" in rule:
        tests.append(f'not header {cmp} :contains "Subject" {_qlist(rule["subject_not"])}')
    if "recipient" in rule:
        tests.append(f'address :all {cmp} :matches ["To", "Cc"] {_qlist(rule["recipient"])}')
    if "recipient_not" in rule:
        tests.append(f'not address :all {cmp} :matches ["To", "Cc"] {_qlist(rule["recipient_not"])}')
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


# --- Retro plan (labels and stars for mail already received) ------------------

SYSTEM_TARGETS = ("inbox", "archive")
SPAM_VERDICTS = ("spam", "phishing")
# Proton scores "[Possible phishing attempt]" mail and every DMARC failure 101.
PHISHING_SCORE = 100


def own_addresses(records, minimum=2):
    """Sender addresses seen at least `minimum` times in Sent: mail from them is your own."""
    counts = collections.Counter(r["from_addr"] for r in records if r["mailbox"] == "Sent" and r.get("from_addr"))
    return {addr for addr, n in counts.items() if n >= minimum}


def missing_targets(rules, mailboxes, extra_labels=()):
    """(labels, folder paths) the rules name but the mailbox lacks; folders parents first.

    Folders include each rule's `history_folder`; `extra_labels` are labels no
    rule sets but the owner uses by hand (e.g. "Waiting").
    """
    wanted = {l for rule in rules for l in rule.get("labels", [])} | set(extra_labels)
    labels = sorted(l for l in wanted if "Labels/" + l not in mailboxes)
    existing = {n.removeprefix("Labels/").casefold(): n for n in mailboxes if n.startswith("Labels/")}
    other_case = sorted(f"{l} (exists as {existing[l.casefold()]})" for l in labels if l.casefold() in existing)
    if other_case:
        raise ValueError(f"labels exist with different case: {other_case}; use the existing spelling")
    folders = []
    for folder in [f for rule in rules for f in (rule.get("folder"), rule.get("history_folder"))]:
        if not folder or folder.lower() in SYSTEM_TARGETS:
            continue
        parts = folder.split("/")
        for i in range(1, len(parts) + 1):
            path = "/".join(parts[:i])
            if "Folders/" + path not in mailboxes and path not in folders:
                folders.append(path)
    # Proton refuses a label named like a top-level folder (and vice versa).
    top = {n.split("/")[1].casefold() for n in mailboxes if n.startswith("Folders/")} | {
        p.casefold() for p in folders if "/" not in p}
    names = {n.removeprefix("Labels/").casefold() for n in mailboxes if n.startswith("Labels/")} | {
        l.casefold() for l in labels}
    clash = sorted(top & names)
    if clash:
        raise ValueError(f"a label and a top-level folder would share a name: {clash}")
    return labels, folders


def retro_plan(rules, records, mailboxes, since, open_since, open_labels, own=(), create=False, surface=False,
               extra_labels=()):
    """Return (actions, rows) for mail already received.

    `records` are all snapshot records (label and Starred records tell which
    labels and stars a message already has), `mailboxes` the snapshot's
    mailbox names, `since` and `open_since` ISO dates compared with the arrival
    time. Only rules with labels or a star count. A message gets the open
    labels and the star only while it is open (arrived from `open_since` on and
    still unread) and trusted (Proton recorded dmarc=pass, no spam verdict, no
    phishing score). With `surface`, open mail whose rule keeps it in INBOX is
    moved there from any folder but Archive, unless its DMARC failed. Mail in
    protected mailboxes or from `own` addresses is left alone.
    """
    has_label = collections.defaultdict(set)
    starred = set()
    for r in records:
        if r["kind"] == "label" and r.get("internal_id"):
            has_label[r["internal_id"]].add(r["mailbox"].removeprefix("Labels/"))
        elif r["mailbox"] == "Starred" and r.get("internal_id"):
            starred.add(r["internal_id"])

    rows, seen = [], set()
    labels = collections.defaultdict(list)   # (mailbox, label) -> messages
    stars = collections.defaultdict(list)    # mailbox -> messages
    moves = collections.defaultdict(list)    # mailbox -> messages
    for r in records:
        if r["kind"] not in INCOMING_KINDS or r["mailbox"] in NOT_INCOMING or r["mailbox"] in bridge.PROTECTED_MAILBOXES:
            continue
        if not {"received", "dmarc", "spam_action"} <= set(r):
            raise ValueError("snapshot records lack arrival time and DMARC result: retake the snapshot")
        arrived = r["received"] or r["date"] or ""
        if arrived < since:
            continue
        rule = first_match(rules, r)
        if not rule or not (rule.get("labels") or rule.get("star")):
            continue
        if not (r.get("internal_id") and r.get("uidvalidity") and r.get("uid")):
            raise ValueError("snapshot records lack internal_id/uidvalidity: retake the snapshot")
        if r["internal_id"] in seen:
            continue
        seen.add(r["internal_id"])
        row = {"record": r, "rule": rule["name"], "arrived": arrived, "add": [], "star": False, "move": False}
        rows.append(row)
        if (r["from_addr"] or "") in own:
            row["skip"] = "own address"
            continue
        # "dunno" is Proton's value for internal and imported mail, not a verdict.
        spam = r["spam_action"] in SPAM_VERDICTS or (r.get("spam_score") or 0) >= PHISHING_SCORE
        row["trusted"] = trusted = r["dmarc"] == "pass" and not spam
        # Unread only: an INBOX that holds years of mail is no to-do list.
        row["open"] = is_open = arrived >= open_since and not r["seen"]
        give_open = is_open and trusted
        row["add"] = [l for l in rule.get("labels", [])
                      if (give_open or l not in open_labels) and l not in has_label[r["internal_id"]]]
        row["star"] = bool(rule.get("star")) and give_open and r["internal_id"] not in starred
        # Surface only from folders an older filter filed into: Archive means done.
        # A DMARC failure (a forged sender of a domain that enforces DMARC) never
        # moves; "none" may, since a domain without a policy proves nothing either way.
        row["move"] = (surface and is_open and not spam and r["dmarc"] != "fail"
                       and r["mailbox"] not in ("INBOX", "Archive")
                       and (rule.get("folder") or "").lower() == "inbox")
        if not (row["add"] or row["star"] or row["move"]):
            wants_open = bool(rule.get("star")) or bool(set(rule.get("labels", [])) & set(open_labels))
            if not is_open and not [l for l in rule.get("labels", []) if l not in open_labels]:
                row["skip"] = "not open; its rule only adds open labels or a star"
            elif is_open and not trusted and wants_open:
                row["skip"] = "open, but no sender proof (DMARC pass, no spam or phishing score)"
            else:
                row["skip"] = "already labelled"
        message = {"uid": r["uid"], "uidvalidity": r["uidvalidity"], "internal_id": r["internal_id"],
                   "message_id": r["message_id"], "rule": rule["name"]}
        for label in row["add"]:
            labels[(r["mailbox"], label)].append(message)
        if row["star"]:
            stars[r["mailbox"]].append(message)
        if row["move"]:
            moves[r["mailbox"]].append(message)

    new_labels, new_folders = missing_targets(rules, mailboxes, extra_labels)
    if (new_labels or new_folders) and not create:
        raise ValueError(f"missing in the mailbox: labels {new_labels}, folders {new_folders} "
                         "(create them first, or pass --create-missing)")

    def by_uid(messages):
        return sorted(messages, key=lambda m: m["uid"])

    actions = [{"type": "create_folder", "path": path} for path in new_folders]
    actions += [{"type": "create_label", "name": name} for name in new_labels]
    actions += [{"type": "add_label", "mailbox": mailbox, "label": label, "messages": by_uid(msgs)}
                for (mailbox, label), msgs in sorted(labels.items())]
    actions += [{"type": "flag", "mailbox": mailbox, "flag": "\\Flagged", "set": True, "messages": by_uid(msgs)}
                for mailbox, msgs in sorted(stars.items())]
    # Moves last: labels and stars are set while the planned UIDs still hold.
    actions += [{"type": "move_messages", "from_mailbox": mailbox, "to_mailbox": "INBOX", "messages": by_uid(msgs)}
                for mailbox, msgs in sorted(moves.items())]
    return actions, rows


def retro_summary(plan, rows, since, open_since):
    """Markdown summary of a retro plan for review: counts, then every matched message."""
    def line(row):
        r = row["record"]
        changes = " ".join([*(f"+{l}" for l in row["add"]), *(["★"] if row["star"] else []),
                            *(["→ INBOX"] if row["move"] else [])]) or f"– ({row.get('skip', '')})"
        state = "unread" if not r["seen"] else "read"
        if not row.get("trusted", True):
            state += ", no DMARC pass" if r["dmarc"] != "pass" else ", spam verdict"
        return (f"| {row['arrived'][:10]} | {state} | {r['from_addr']} | {(r['subject'] or '')[:60]} "
                f"| {_short(r['mailbox'])} | {row['rule'][:40]} | {changes} |")

    newest_first = sorted(rows, key=lambda row: row["arrived"], reverse=True)
    open_rows = [row for row in newest_first if row.get("open")]
    older = [row for row in newest_first if not row.get("open")]
    added = collections.Counter(l for row in rows for l in row["add"])
    skips = collections.Counter(row["skip"] for row in rows if row.get("skip"))
    creates = [f"{a['type']} {a.get('path') or a.get('name')}" for a in plan["actions"] if a["type"].startswith("create")]
    table = ["| arrived | state | from | subject | folder | rule | changes |", "|---|---|---|---|---|---|---|"]
    out = [f"# Plan {plan['plan_id']}: labels, stars and INBOX for mail already received", "",
           f"Snapshot `{plan['snapshot']}`. Mail that arrived since {since}. Open = arrived since {open_since} and "
           "still unread; open labels and the star only with a DMARC pass and no spam or phishing score.", "",
           f"- messages matched: {len(rows)} ({len(open_rows)} open)",
           "- create: " + (", ".join(creates) or "nothing"),
           "- labels to add: " + (", ".join(f"{l} {n}" for l, n in added.most_common()) or "none"),
           f"- stars to set: {sum(row['star'] for row in rows)}",
           f"- moved back to INBOX: {sum(row['move'] for row in rows)}",
           *(f"- nothing to do, {why}: {n}" for why, n in skips.most_common()), "",
           "| rule | matches |", "|---|--:|",
           *(f"| {name} | {n} |" for name, n in collections.Counter(row["rule"] for row in rows).most_common()), "",
           "## Actions", "", "```",
           *(f"{a['type']:<14} {a.get('mailbox') or a.get('from_mailbox') or '':<35} "
             f"{a.get('label') or a.get('flag') or a.get('to_mailbox') or a.get('path') or a.get('name')}"
             f"  {len(a.get('messages') or [])}" for a in plan["actions"]), "```", "",
           "## Open", "", *table, *map(line, open_rows), "",
           "## Older (type labels only; name any that are still open)", "", *table, *map(line, older), ""]
    return "\n".join(out)


# --- Refile plan (file existing mail where the rules put new mail) --------------

def mailbox_of(folder):
    """The mailbox name of a rule folder: INBOX, Archive or Folders/<path>."""
    if folder.lower() == "inbox":
        return "INBOX"
    if folder.lower() == "archive":
        return "Archive"
    return "Folders/" + folder


REFILE_CHUNK = 1000   # messages per move action, so a plan's journal shows progress


def _home(rule):
    folder = (rule or {}).get("folder") or ""
    return folder if folder and folder.lower() not in SYSTEM_TARGETS else ""


def refile_plan(rules, records, mailboxes, sources, open_since, own=(), keep_since=None):
    """Return (actions, rows): moves that file the mail in `sources` where the rules put it.

    Nothing is created; every target must exist. Rules are applied first-match
    as in the filter, own mail counts as matching no rule, and Archive is never
    emptied into INBOX (Archive means done). Handled mail of an INBOX rule goes
    to its `history_folder`, else where the first matching home rule would file
    it (so a thread stays together), else to Archive. A star keeps mail open
    only in INBOX, and so does personal (non-bulk) INBOX mail that arrived from
    `keep_since` on, read or not: a conversation of this week is not done just
    because it was read. Mail from elsewhere returns to INBOX only when
    personal, unread, recent and neither a DMARC failure nor spam.
    """
    starred = {r["internal_id"] for r in records if r["mailbox"] == "Starred" and r.get("internal_id")}
    home_rules = [rule for rule in rules if _home(rule)]
    rows, seen = [], set()
    moves = collections.defaultdict(list)   # (source, target) -> messages
    for r in records:
        if r["mailbox"] not in sources or r["kind"] not in INCOMING_KINDS or r["mailbox"] in bridge.PROTECTED_MAILBOXES:
            continue
        if not (r.get("internal_id") and r.get("uidvalidity") and r.get("uid")) or "received" not in r:
            raise ValueError("snapshot records lack internal_id/uidvalidity/arrival time: retake the snapshot")
        if r["internal_id"] in seen:
            continue
        seen.add(r["internal_id"])
        rule = None if (r["from_addr"] or "") in own else first_match(rules, r)
        is_starred = r["internal_id"] in starred
        arrived = r["received"] or r["date"] or ""
        recent_unread = not r["seen"] and arrived >= open_since
        if r["mailbox"] != "INBOX":
            # Only personal mail comes back into INBOX, and never on a forged or spam-scored sender.
            recent_unread = (recent_unread and not r["bulk"] and r.get("dmarc") != "fail"
                             and r.get("spam_action") not in SPAM_VERDICTS
                             and (r.get("spam_score") or 0) < PHISHING_SCORE)
        kept_recent = bool(keep_since) and r["mailbox"] == "INBOX" and not r["bulk"] and arrived >= keep_since
        is_open = (is_starred and r["mailbox"] == "INBOX") or recent_unread or kept_recent
        later_home = first_match(home_rules, r) if rule and not _home(rule) else None
        if _home(rule):
            target, why = mailbox_of(_home(rule)), "home folder"
        elif rule and (rule.get("folder") or "").lower() == "archive":
            target, why = "Archive", "rule files to Archive"
        elif is_open:
            target, why = "INBOX", "open" if (recent_unread or is_starred) else "recent personal mail, kept"
        elif rule and rule.get("history_folder"):
            target, why = mailbox_of(rule["history_folder"]), "handled, history folder"
        elif later_home:
            target, why = mailbox_of(_home(later_home)), "handled, home of the next matching rule"
        else:
            target, why = "Archive", "handled" if rule else "handled, no rule"
        if is_starred and r["mailbox"] == "INBOX":
            target, why = "INBOX", "starred"
        if target == "INBOX" and r["mailbox"] == "Archive":
            target, why = "Archive", why + " (Archive means done)"
        row = {"record": r, "rule": rule["name"] if rule else None, "target": target, "why": why,
               "move": target != r["mailbox"]}
        rows.append(row)
        if row["move"]:
            moves[(r["mailbox"], target)].append({"uid": r["uid"], "uidvalidity": r["uidvalidity"],
                                                  "internal_id": r["internal_id"], "message_id": r["message_id"],
                                                  **({"rule": rule["name"]} if rule else {})})
    missing = sorted({target for _, target in moves if target not in mailboxes})
    if missing:
        raise ValueError(f"targets missing in the mailbox: {missing} (create them first)")
    actions = []
    for (source, target), msgs in sorted(moves.items()):
        msgs = sorted(msgs, key=lambda m: m["uid"])
        actions += [{"type": "move_messages", "from_mailbox": source, "to_mailbox": target,
                     "messages": msgs[i:i + REFILE_CHUNK]} for i in range(0, len(msgs), REFILE_CHUNK)]
    return actions, rows


def refile_summary(plan, rows, open_since):
    """Markdown summary of a refile plan: where everything goes, why, and samples."""
    flows = collections.Counter((row["record"]["mailbox"], row["target"]) for row in rows)
    reasons = collections.Counter((row["target"], row["why"]) for row in rows)
    out = [f"# Plan {plan['plan_id']}: re-file existing mail where the rules put new mail", "",
           f"Snapshot `{plan['snapshot']}`. Open = starred, or unread and arrived since {open_since}; "
           "open mail stays in (or returns to) INBOX, never out of Archive.", "",
           f"- messages considered: {len(rows)}; moved: {sum(row['move'] for row in rows)}; "
           f"staying: {sum(not row['move'] for row in rows)}", "",
           "| from | to | messages |", "|---|---|--:|",
           *(f"| {_short(s)} | {_short(t)} | {n} |" for (s, t), n in sorted(flows.items(), key=lambda kv: -kv[1])), "",
           "| to | why | messages |", "|---|---|--:|",
           *(f"| {_short(t)} | {w} | {n} |" for (t, w), n in sorted(reasons.items(), key=lambda kv: -kv[1])), "",
           "## Samples per target (newest first, up to 15)", ""]
    by_target = collections.defaultdict(list)
    for row in rows:
        if row["move"]:
            by_target[row["target"]].append(row)
    for target, group in sorted(by_target.items(), key=lambda kv: -len(kv[1])):
        out += [f"### {_short(target)} ({len(group)})", ""]
        for row in sorted(group, key=lambda x: x["record"].get("received") or "", reverse=True)[:15]:
            r = row["record"]
            out.append(f"- {(r.get('received') or '')[:10]} {'unread ' if not r['seen'] else ''}"
                       f"{r['from_addr']} — {(r['subject'] or '')[:70]} ({row['rule'] or 'no rule'}; {row['why']})")
        out.append("")
    return "\n".join(out)


# --- Commands -----------------------------------------------------------------

def _load_records(snapshot):
    with open(snapshot / "headers.jsonl", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def _load_snapshot(snapshot):
    seen, unique = set(), []
    for r in _load_records(snapshot):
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["test", "sieve", "plan", "refile"])
    parser.add_argument("--rules", type=pathlib.Path, default=rules_path())
    parser.add_argument("--snapshot", type=pathlib.Path, help="snapshot dir (default: latest)")
    parser.add_argument("--since", default=(dt.date.today() - dt.timedelta(days=365)).isoformat())
    parser.add_argument("--open-since", default=(dt.date.today() - dt.timedelta(days=90)).isoformat(),
                        help="plan: mail from this date on also gets the open labels and the star")
    parser.add_argument("--open-label", action="append", help="plan: label meaning 'still open' (default: Action)")
    parser.add_argument("--own-address", action="append", default=[],
                        help="plan: your own address (senders seen at least twice in Sent count too)")
    parser.add_argument("--create-missing", action="store_true",
                        help="plan: create the labels and folders the rules name but the mailbox lacks")
    parser.add_argument("--surface", action="store_true",
                        help="plan: move open unread mail whose rule keeps it in INBOX back to INBOX")
    parser.add_argument("--extra-label", action="append", default=[],
                        help="plan: also create this label if missing (one no rule sets, e.g. Waiting)")
    parser.add_argument("--keep-since", default=(dt.date.today() - dt.timedelta(days=30)).isoformat(),
                        help="refile: personal INBOX mail that arrived from this date on stays, read or not")
    parser.add_argument("--source", action="append", default=[],
                        help="refile: mailbox to re-file, e.g. INBOX or Folders/Gmail (repeatable)")
    parser.add_argument("--plan-id", help="plan/refile: id and directory name under data/plans")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # not when stdout is captured
        sys.stdout.reconfigure(encoding="utf-8")

    try:
        since = dt.date.fromisoformat(args.since).isoformat()
        open_since = dt.date.fromisoformat(args.open_since).isoformat()
    except ValueError as exc:
        parser.error(f"dates must be YYYY-MM-DD: {exc}")
    if open_since < since:
        parser.error("--open-since must not be earlier than --since")
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    plan_id = args.plan_id or f"{stamp[:8]}-{'refile' if args.command == 'refile' else 'retro-labels'}"
    if not config.PLAN_ID_RE.fullmatch(plan_id):
        parser.error("--plan-id may only contain letters, digits, '.', '_' and '-'")

    source = args.rules.read_bytes()
    source_hash = hashlib.sha256(source).hexdigest()
    rules, settings = load_rules(args.rules)
    if args.command != "sieve":
        snapshot = args.snapshot or config.latest_snapshot()

    if args.command in ("plan", "refile"):
        out = config.DATA_DIR / "plans" / plan_id / "plan.json"
        if out.exists():
            parser.error(f"{out} exists: a plan is never overwritten, choose another --plan-id")
        mailboxes = {b["name"] for b in json.loads((snapshot / "mailboxes.json").read_text(encoding="utf-8"))}
        records = _load_records(snapshot)
        own = own_addresses(records) | {a.lower() for a in args.own_address}
        snapshot_ref = config.repo_relative(snapshot)

    if args.command == "test":
        text = report(rules, settings, _load_snapshot(snapshot), since)
        out = config.DATA_DIR / "reports" / f"rules-{stamp}.md"
    elif args.command == "refile":
        unknown = sorted(set(args.source) - mailboxes)
        if not args.source or unknown:
            parser.error(f"--source must name mailboxes of the snapshot (unknown: {unknown})")
        try:
            keep_since = dt.date.fromisoformat(args.keep_since).isoformat()
        except ValueError as exc:
            parser.error(f"--keep-since must be YYYY-MM-DD: {exc}")
        actions, rows = refile_plan(rules, records, mailboxes, set(args.source), open_since, own=own,
                                    keep_since=keep_since)
        plan = {"plan_id": plan_id, "created": dt.datetime.now().isoformat(timespec="seconds"),
                "snapshot": snapshot_ref,
                "source": {"rules_sha256": source_hash, "open_since": open_since, "sources": sorted(args.source),
                           "own_addresses": len(own)},
                "actions": actions}
        out.parent.mkdir(parents=True, exist_ok=True)
        (out.parent / "summary.md").write_text(refile_summary(plan, rows, open_since), encoding="utf-8", newline="\n")
        text = json.dumps(plan, ensure_ascii=False, indent=1) + "\n"
    elif args.command == "plan":
        open_labels = sorted(set(args.open_label or ["Action"]))
        actions, rows = retro_plan(rules, records, mailboxes, since, open_since, set(open_labels), own=own,
                                   create=args.create_missing, surface=args.surface,
                                   extra_labels=args.extra_label)
        plan = {"plan_id": plan_id, "created": dt.datetime.now().isoformat(timespec="seconds"),
                "snapshot": snapshot_ref,
                "source": {"rules_sha256": source_hash, "since": since, "open_since": open_since,
                           "open_labels": open_labels, "own_addresses": len(own),
                           "create_missing": args.create_missing, "surface": args.surface},
                "actions": actions}
        out.parent.mkdir(parents=True, exist_ok=True)
        (out.parent / "summary.md").write_text(retro_summary(plan, rows, since, open_since),
                                               encoding="utf-8", newline="\n")
        creates = [a for a in actions if a["type"].startswith("create_")]
        if creates:
            # Applied first, so the filter naming these can be saved before any
            # message changes; plan.json then reports them as already existing.
            create = {**plan, "plan_id": plan_id + "-create", "actions": creates}
            (out.parent / "create.json").write_text(json.dumps(create, ensure_ascii=False, indent=1) + "\n",
                                                    encoding="utf-8", newline="\n")
        text = json.dumps(plan, ensure_ascii=False, indent=1) + "\n"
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
