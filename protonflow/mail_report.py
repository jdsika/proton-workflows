"""Summarize a header snapshot: how mail is filed and labeled today.

Reads <data dir>/snapshots/<latest>/headers.jsonl and writes a Markdown report
to <data dir>/reports/. Personal correspondents are only reported by domain; bulk
senders (with List-ID / List-Unsubscribe) also by address.
"""
import argparse
import collections
import json
import pathlib
import sys

from . import config

MULTI_PART_SUFFIXES = {"co.uk", "org.uk", "ac.uk", "com.au", "co.jp", "co.nz", "com.br", "co.za", "com.tr"}
NOT_INCOMING = {"Sent", "Drafts"}
PARTITION_KINDS = {"system", "folder"}


def domain_of(addr):
    if not addr or "@" not in addr:
        return "(none)"
    parts = addr.rsplit("@", 1)[1].strip(".>").lower().split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in MULTI_PART_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def pct(part, whole):
    return f"{100 * part / whole:.0f}%" if whole else "-"


def top(counter, n):
    return ", ".join(f"{k} ({v})" for k, v in counter.most_common(n))


def short(name):
    return name.removeprefix("Folders/").removeprefix("Labels/")


def load(snapshot):
    with open(snapshot / "headers.jsonl", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


class Stats:
    def __init__(self):
        self.total = self.unread = self.bulk = 0
        self.domains = collections.Counter()
        self.boxes = collections.Counter()
        self.labels = collections.Counter()
        self.first = self.last = None

    def add(self, r, labels=()):
        self.total += 1
        self.unread += not r["seen"]
        self.bulk += r["bulk"]
        self.domains[domain_of(r["from_addr"])] += 1
        self.boxes[r["mailbox"]] += 1
        self.labels.update(labels)
        if r["date"]:
            year = r["date"][:4]
            self.first = min(self.first or year, year)
            self.last = max(self.last or year, year)


def build(records):
    partition = [r for r in records if r["kind"] in PARTITION_KINDS]
    me = {r["from_addr"] for r in partition if r["mailbox"] in NOT_INCOMING and r["from_addr"]}
    labels_of = collections.defaultdict(set)
    for r in records:
        if r["kind"] == "label" and r["message_id"]:
            labels_of[r["message_id"]].add(short(r["mailbox"]))
    incoming = [r for r in partition if r["mailbox"] not in NOT_INCOMING and r["from_addr"] not in me]
    return partition, incoming, labels_of, me


def report(records, snapshot_name):
    partition, incoming, labels_of, me = build(records)
    out = [f"# Mail report — snapshot {snapshot_name}", ""]

    def labels(r):
        return labels_of.get(r["message_id"], ()) if r["message_id"] else ()

    # Mailbox overview.
    per_box = collections.defaultdict(Stats)
    for r in records:
        per_box[r["mailbox"]].add(r)
    out += ["## Mailboxes", "", "| mailbox | kind | msgs | unread | bulk | years | top sender domains |",
            "|---|---|--:|--:|--:|---|---|"]
    kinds = {r["mailbox"]: r["kind"] for r in records}
    for name in sorted(per_box, key=lambda n: (kinds[n] != "system", kinds[n], n.lower())):
        s = per_box[name]
        out.append(f"| {name} | {kinds[name]} | {s.total} | {pct(s.unread, s.total)} | {pct(s.bulk, s.total)} "
                   f"| {s.first}–{s.last} | {top(s.domains, 5)} |")

    # Sender domains across the folder partition.
    per_domain = collections.defaultdict(Stats)
    for r in incoming:
        per_domain[domain_of(r["from_addr"])].add(r, labels(r))
    ranked = sorted(per_domain.items(), key=lambda kv: -kv[1].total)
    out += ["", f"## Top sender domains (incoming, {len(incoming)} msgs, {len(per_domain)} domains)", "",
            "| domain | msgs | unread | bulk | years | filed in | labels |", "|---|--:|--:|--:|---|---|---|"]
    for domain, s in ranked[:120]:
        filed = ", ".join(f"{short(k)} ({v})" for k, v in s.boxes.most_common(4))
        out.append(f"| {domain} | {s.total} | {pct(s.unread, s.total)} | {pct(s.bulk, s.total)} "
                   f"| {s.first}–{s.last} | {filed} | {top(s.labels, 3)} |")

    # Domains that already have a custom folder but still leak into INBOX/Archive.
    out += ["", "## Domains split between a custom folder and INBOX/Archive", "",
            "| domain | in folders | in INBOX | in Archive |", "|---|---|--:|--:|"]
    for domain, s in ranked:
        in_folders = {k: v for k, v in s.boxes.items() if k.startswith("Folders/")}
        loose = s.boxes["INBOX"] + s.boxes["Archive"]
        if in_folders and loose:
            folders = ", ".join(f"{short(k)} ({v})" for k, v in sorted(in_folders.items(), key=lambda kv: -kv[1]))
            out.append(f"| {domain} | {folders} | {s.boxes['INBOX']} | {s.boxes['Archive']} |")

    # Unfiled mail.
    for box, n in (("INBOX", 80), ("Archive", 50)):
        doms = collections.defaultdict(Stats)
        for r in incoming:
            if r["mailbox"] == box:
                doms[domain_of(r["from_addr"])].add(r, labels(r))
        out += ["", f"## {box}: top sender domains", "", "| domain | msgs | unread | bulk | years | labels |",
                "|---|--:|--:|--:|---|---|"]
        for domain, s in sorted(doms.items(), key=lambda kv: -kv[1].total)[:n]:
            out.append(f"| {domain} | {s.total} | {pct(s.unread, s.total)} | {pct(s.bulk, s.total)} "
                       f"| {s.first}–{s.last} | {top(s.labels, 3)} |")

    # Labels: where labeled mail lives and who sends it.
    by_mid = {}
    for r in partition:
        if r["message_id"]:
            by_mid.setdefault(r["message_id"], r["mailbox"])
    out += ["", "## Labels", "", "| label | msgs | filed in | top sender domains |", "|---|--:|---|---|"]
    for name in sorted(n for n in per_box if kinds[n] == "label"):
        filed = collections.Counter()
        for r in records:
            if r["mailbox"] == name:
                filed[short(by_mid.get(r["message_id"], "(unknown)"))] += 1
        s = per_box[name]
        out.append(f"| {short(name)} | {s.total} | {top(filed, 4)} | {top(s.domains, 6)} |")

    # Bulk senders by address.
    bulk = collections.defaultdict(Stats)
    for r in incoming:
        if r["bulk"]:
            bulk[r["from_addr"]].add(r, labels(r))
    out += ["", "## Top bulk sender addresses", "", "| address | msgs | unread | filed in | labels |",
            "|---|--:|--:|---|---|"]
    for addr, s in sorted(bulk.items(), key=lambda kv: -kv[1].total)[:80]:
        filed = ", ".join(f"{short(k)} ({v})" for k, v in s.boxes.most_common(3))
        out.append(f"| {addr} | {s.total} | {pct(s.unread, s.total)} | {filed} | {top(s.labels, 3)} |")

    # Own addresses and recipients.
    recipients = collections.Counter(a for r in incoming for a in set(r["to"] + r["cc"]))
    out += ["", "## Own addresses", "", f"Sending addresses (from Sent/Drafts): {', '.join(sorted(me))}", "",
            "Most frequent recipient addresses of incoming mail:", ""]
    out += [f"- {a}: {c}" for a, c in recipients.most_common(25)]

    # Volume per year.
    years = collections.Counter(r["date"][:4] for r in incoming if r["date"])
    out += ["", "## Incoming volume per year", "", "| year | msgs |", "|---|--:|"]
    out += [f"| {y} | {c} |" for y, c in sorted(years.items())]
    return "\n".join(out) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", help="snapshot directory (default: latest)")
    parser.add_argument("--root", default=config.DATA_DIR, help="data directory")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    root = pathlib.Path(args.root)
    snapshot = pathlib.Path(args.snapshot) if args.snapshot else max((root / "snapshots").iterdir())
    text = report(load(snapshot), snapshot.name)
    out = root / "reports" / f"{snapshot.name}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(f"report: {out}")


if __name__ == "__main__":
    main()
