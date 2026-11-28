"""Probe whether the installed filter does what the rules intend (read-only).

For every message that arrived after --since (e.g. the time the filter was
saved), compare the rules' intent with the snapshot: the folder (INBOX or a
folder path), every label, and the star. Mail the filter never acts on is not
judged: spam and trash, your own mail, and mail no rule matches.

    protonflow probe --since YYYY-MM-DDTHH:MM [--snapshot DIR]

A difference on mail you have not opened yet is a FAIL: it is in the wrong
folder (Archive excepted) or lacks an intended label or the star. A
difference on mail you have read, or mail in Archive, may be your own doing
(filed, archived, unstarred, a label removed) and is listed as "changed
after arrival?". Output: <data dir>/reports/probe-<timestamp>.md; exit code 1
if anything failed.
"""
import argparse
import collections
import datetime as dt
import json
import pathlib
import sys

from . import config, mail_rules

SKIP_MAILBOXES = ("Spam", "Trash", "Sent", "Drafts", "All Mail", "Starred")


def expected_mailbox(rule):
    folder = (rule.get("folder") or "").strip()
    if not folder:
        return None
    if folder.lower() == "inbox":
        return "INBOX"
    if folder.lower() == "archive":
        return "Archive"
    return "Folders/" + folder


def probe(rules, records, since, own=(), unmatched=None):
    """Return a list of results, one per judged message: {record, rule, checks: [(what, ok, note)]}.

    The probe shares the rules' Python model with the plans, so it finds where
    the filter (or an older filter) deviates from the rules, not where the
    rules themselves miss your intent. For that, new mail no rule matches is
    appended to `unmatched` (if given) for a human look.
    """
    labels_of = collections.defaultdict(set)
    starred = set()
    for r in records:
        if r["kind"] == "label" and r.get("internal_id"):
            labels_of[r["internal_id"]].add(r["mailbox"].removeprefix("Labels/"))
        elif r["mailbox"] == "Starred" and r.get("internal_id"):
            starred.add(r["internal_id"])

    results, seen = [], set()
    for r in records:
        if r["kind"] not in mail_rules.INCOMING_KINDS or r["mailbox"] in SKIP_MAILBOXES:
            continue
        if (r.get("received") or "") < since or not r.get("internal_id") or r["internal_id"] in seen:
            continue
        seen.add(r["internal_id"])
        if (r["from_addr"] or "") in own:
            continue
        rule = mail_rules.first_match(rules, r)
        if not rule:
            if unmatched is not None:
                unmatched.append(r)
            continue
        checks = []
        if (r.get("spam_score") or 0) >= mail_rules.PHISHING_SCORE or r.get("dmarc") == "fail":
            # The filter's spam guard skips mail at or above Proton's threshold.
            checks.append(("spam guard", None, f"score {r.get('spam_score')}, DMARC {r.get('dmarc')}: "
                                               "the filter may have skipped it"))
        want = expected_mailbox(rule)
        if want and r["mailbox"] != want:
            if r["seen"] or r["mailbox"] == "Archive":
                checks.append(("folder", None, f"in {r['mailbox']}, intended {want}: moved after arrival?"))
            else:
                checks.append(("folder", False, f"in {r['mailbox']}, intended {want}"))
        elif want:
            checks.append(("folder", True, want))
        for label in rule.get("labels", []):
            if label in labels_of[r["internal_id"]]:
                checks.append((f"label {label}", True, ""))
            elif r["seen"]:
                checks.append((f"label {label}", None, "missing on read mail: removed after reading?"))
            else:
                checks.append((f"label {label}", False, "missing on unread mail"))
        if rule.get("star"):
            if r["internal_id"] in starred:
                checks.append(("star", True, ""))
            elif r["seen"]:
                checks.append(("star", None, "not starred, read: unstarred after reading?"))
            else:
                checks.append(("star", False, "not starred, unread"))
        results.append({"record": r, "rule": rule["name"], "checks": checks})
    return results


def report(results, since, snapshot, unmatched=()):
    failed = [x for x in results if any(ok is False for _, ok, _ in x["checks"])]
    unsure = [x for x in results if x not in failed and any(ok is None for _, ok, _ in x["checks"])]
    per_rule = collections.defaultdict(lambda: [0, 0, 0])
    for x in results:
        per_rule[x["rule"]][0] += 1
        per_rule[x["rule"]][1] += x in failed
        per_rule[x["rule"]][2] += x in unsure

    def line(x):
        r = x["record"]
        notes = "; ".join(f"{what}: {note}" for what, ok, note in x["checks"] if ok is not True)
        return (f"| {r['received'][:16]} | {'unread' if not r['seen'] else 'read'} | {r['from_addr']} "
                f"| {(r['subject'] or '')[:60]} | {x['rule'][:40]} | {notes} |")

    table = ["| arrived | state | from | subject | rule | difference |", "|---|---|---|---|---|---|"]
    out = [f"# Filter probe: mail arrived since {since}", "",
           f"Snapshot `{snapshot}`. Judged: {len(results)} messages matched by a rule; "
           f"**{len(failed)} failed**, {len(unsure)} changed after arrival?", "",
           "| rule | judged | failed | changed? |", "|---|--:|--:|--:|",
           *(f"| {name} | {n} | {f} | {u} |" for name, (n, f, u) in sorted(per_rule.items())), "",
           "## Failed", "", *table, *map(line, failed), "",
           "## Changed after arrival?", "", *table, *map(line, unsure), "",
           f"## Matched by no rule ({len(unmatched)}): does any of these need a rule?", "",
           "| arrived | state | folder | from | subject |", "|---|---|---|---|---|",
           *(f"| {r['received'][:16]} | {'unread' if not r['seen'] else 'read'} | {r['mailbox']} | {r['from_addr']} "
             f"| {(r['subject'] or '')[:70]} |" for r in sorted(unmatched, key=lambda r: r["received"])), ""]
    return "\n".join(out), len(failed)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--since", required=True, help="ISO date or time (UTC), e.g. when the filter was saved")
    parser.add_argument("--snapshot", type=pathlib.Path, help="snapshot dir (default: latest)")
    parser.add_argument("--rules", type=pathlib.Path, default=mail_rules.rules_path())
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # not when stdout is captured
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        when = dt.datetime.fromisoformat(args.since)
    except ValueError as exc:
        parser.error(f"--since: {exc}")
    since = (when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc).isoformat()

    snapshot = args.snapshot or config.latest_snapshot()
    records = mail_rules._load_records(snapshot)
    if records and "received" not in records[0]:
        parser.error("the snapshot has no arrival times: retake it with the current snapshot tool")
    rules, _ = mail_rules.load_rules(args.rules)
    unmatched = []
    results = probe(rules, records, since, own=mail_rules.own_addresses(records), unmatched=unmatched)
    text, failed = report(results, since, snapshot.name, unmatched)
    out = config.DATA_DIR / "reports" / f"probe-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8", newline="\n")
    print(f"probe: {out}\njudged {len(results)}, failed {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
