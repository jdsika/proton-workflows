"""Write a plan that takes labels off all their messages, and optionally deletes them.

    protonflow labels clear --label NAME [--label NAME ...] [--delete] [--plan-id ID]

For labels that carry no information, e.g. the ones an import from another
provider adds to every message. Only the labels change: every message stays in
its folder. The plan lists each message with the folder it lives in, so its
undo can put the label back. With --delete, each label is deleted after it has
been emptied; `apply` deletes it only if it is really empty by then.

Output: <data dir>/plans/<plan id>/plan.json and summary.md. Review and
approve the plan like any other (docs/write-gate.md).
"""
import argparse
import collections
import datetime as dt
import json
import pathlib
import re
import sys

from . import config

CHUNK = 1000   # messages per action, so the journal shows progress


def clear_plan(records, mailboxes, labels, delete=False):
    """Return (actions, counts): remove_label for every message of each label, then deletes."""
    missing = sorted(name for name in labels if "Labels/" + name not in mailboxes)
    if missing:
        raise ValueError(f"labels not in the snapshot: {missing}")
    folder_of = {}
    for r in records:
        if r["kind"] in ("system", "folder") and r.get("internal_id"):
            folder_of.setdefault(r["internal_id"], r["mailbox"])
    actions, counts = [], collections.Counter()
    for name in labels:
        messages = []
        for r in records:
            if r["mailbox"] != "Labels/" + name:
                continue
            if not (r.get("internal_id") and r.get("uidvalidity") and r.get("uid")):
                raise ValueError("snapshot records lack internal_id/uidvalidity: retake the snapshot")
            messages.append({"uid": r["uid"], "uidvalidity": r["uidvalidity"], "internal_id": r["internal_id"],
                             "message_id": r["message_id"], "folder": folder_of.get(r["internal_id"])})
            counts[(name, folder_of.get(r["internal_id"]) or "unknown")] += 1
        messages.sort(key=lambda m: m["uid"])
        actions += [{"type": "remove_label", "label": name, "messages": messages[i:i + CHUNK]}
                    for i in range(0, len(messages), CHUNK)]
    if delete:
        actions += [{"type": "delete_empty_label", "name": name} for name in labels]
    return actions, counts


def summary(plan, counts):
    labels = plan["source"]["labels"]
    out = [f"# Plan {plan['plan_id']}: clear labels", "",
           f"Snapshot `{plan['snapshot']}`. Takes the labels below off all their messages; "
           "no message changes folder.", "",
           "| label | folder of the message | messages |", "|---|---|--:|",
           *(f"| {name} | {folder} | {n} |" for (name, folder), n in sorted(counts.items())), "",
           f"- labels cleared: {', '.join(labels)}",
           f"- then deleted when empty: {'yes' if plan['source']['delete'] else 'no'}", ""]
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["clear"])
    parser.add_argument("--label", action="append", required=True, help="label to clear (repeatable)")
    parser.add_argument("--delete", action="store_true", help="delete each label once it is empty")
    parser.add_argument("--snapshot", type=pathlib.Path, help="snapshot dir (default: latest)")
    parser.add_argument("--plan-id", help="id and directory name under data/plans")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")

    plan_id = args.plan_id or dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-clear-labels"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", plan_id):
        parser.error("--plan-id may only contain letters, digits, '.', '_' and '-'")
    out = config.DATA_DIR / "plans" / plan_id / "plan.json"
    if out.exists():
        parser.error(f"{out} exists: a plan is never overwritten, choose another --plan-id")
    snapshot = args.snapshot or config.latest_snapshot()
    mailboxes = {b["name"] for b in json.loads((snapshot / "mailboxes.json").read_text(encoding="utf-8"))}
    with open(snapshot / "headers.jsonl", encoding="utf-8") as fh:
        records = [json.loads(line) for line in fh]
    labels = list(dict.fromkeys(args.label))
    try:
        actions, counts = clear_plan(records, mailboxes, labels, delete=args.delete)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        snapshot_ref = snapshot.resolve().relative_to(config.REPO_ROOT).as_posix()
    except ValueError:
        snapshot_ref = str(snapshot.resolve())
    plan = {"plan_id": plan_id, "created": dt.datetime.now().isoformat(timespec="seconds"),
            "snapshot": snapshot_ref, "source": {"labels": labels, "delete": args.delete}, "actions": actions}
    out.parent.mkdir(parents=True, exist_ok=True)
    (out.parent / "summary.md").write_text(summary(plan, counts), encoding="utf-8", newline="\n")
    # LF only, so the file's sha256 is the same on every OS.
    out.write_text(json.dumps(plan, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"clear: {out}")
    print(f"messages: {sum(counts.values())} in {len(labels)} labels")
    return 0


if __name__ == "__main__":
    main()
