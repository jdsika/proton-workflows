"""Expected documents: did every recurring statement, bill and certificate arrive? (read-only)

A filter cannot notice mail that never comes. This report checks recurring
documents against a snapshot, period by period.

    protonflow expected [--snapshot DIR] [--today YYYY-MM-DD]

The list lives in <profile dir>/expected.toml (personal, git-ignored):

    [[doc]]
    name = "Card statement (Example Bank)"
    from = ["statements@bank.example"]       # same conditions as the mail rules
    subject = ["Your statement"]             # use the document's exact subject
    every = "month"                          # "month" or "year"
    due = 7                                  # month: day of the month; year: "MM-DD"
    grace_days = 3                           # optional, default 3
    since = "2025-01-01"                     # optional: expected from this date on
    until = "2027-12-31"                     # optional: no longer expected after this date
    subject_date = true                      # optional: the period is the date
                                             # (DD.MM.YYYY) the subject names

Statuses per period:
- ARRIVED: a matching message, outside Spam and Trash, arrived in the period
  (local time; or with `subject_date`, the subject names a date in it);
- ARRIVED?: matching mail exists only in Spam or Trash: possibly a phishing
  look-alike, so it counts as missing;
- LATE?: nothing in the period, but the next period has two or more: probably
  delivered late (not counted as missing);
- MISSING: due date plus grace days passed without a match;
- PENDING: not due yet;
- NOT EXPECTED: before `since` (or its due date is), or without `since` before
  the first matching message ever; or after `until`.
Every listed message shows its subject, so a wrong match is visible.
Output: <data dir>/reports/expected-<timestamp>.md; exit code 1 if a period is
MISSING or ARRIVED?.
"""
import argparse
import calendar
import datetime as dt
import pathlib
import re
import sys
import tomllib

from . import config, mail_rules

MONTHS_SHOWN = 12
YEARS_SHOWN = 3
FIELDS = {"name", "every", "due", "grace_days", "since", "until", "subject_date", *mail_rules.CONDITIONS}
_SUBJECT_DATE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")
UNSEEN_PLACES = ("Spam", "Trash")
PROBLEMS = ("MISSING", "ARRIVED?")


def local_date(message):
    """The local calendar date a message arrived (snapshots store UTC)."""
    stamp = message.get("received") or message.get("date") or ""
    try:
        return dt.datetime.fromisoformat(stamp).astimezone().date().isoformat()
    except ValueError:
        return stamp[:10]


def doc_date(doc, message):
    """The date a message counts for: the subject's DD.MM.YYYY if asked for and present, else its arrival."""
    if doc.get("subject_date"):
        found = _SUBJECT_DATE.search(message.get("subject") or "")
        if found:
            try:
                return dt.date(int(found.group(3)), int(found.group(2)), int(found.group(1))).isoformat()
            except ValueError:
                pass
    return local_date(message)


def expected_path():
    return config.PROFILE_DIR / "expected.toml"


def load_expected(path):
    docs = tomllib.loads(path.read_text(encoding="utf-8")).get("doc", [])
    for i, doc in enumerate(docs, 1):
        name = doc.get("name") or f"#{i}"
        unknown = set(doc) - FIELDS
        if unknown:
            raise ValueError(f"expected {name}: unknown keys {sorted(unknown)}")
        if doc.get("every") not in ("month", "year"):
            raise ValueError(f"expected {name}: every must be 'month' or 'year'")
        if not any(k in doc for k in ("from", "subject", "recipient")):
            raise ValueError(f"expected {name}: needs from, subject or recipient")
        due_date(doc, 2001, 1)  # validates `due` (2001: not a leap year)
        for key in ("since", "until"):
            if key in doc:
                dt.date.fromisoformat(str(doc[key]))
    return docs


def due_date(doc, year, month):
    """The due date of the period (year, month); month is ignored for yearly documents.

    The day is clamped to the month's length (31 → 30 or 28/29, 02-29 → 02-28).
    """
    if doc["every"] == "month":
        day = int(doc["due"])
        if not 1 <= day <= 31:
            raise ValueError(f"expected {doc['name']}: due must be a day of the month")
    else:
        try:
            month, day = (int(x) for x in str(doc["due"]).split("-"))
        except ValueError:
            raise ValueError(f"expected {doc['name']}: due must be MM-DD") from None
        if not (1 <= month <= 12 and 1 <= day <= 31):
            raise ValueError(f"expected {doc['name']}: due must be MM-DD")
    return dt.date(year, month, min(day, calendar.monthrange(year, month)[1]))


def periods(doc, today):
    """[(key, start, end, due)] for the periods shown, oldest first, current last."""
    out = []
    if doc["every"] == "month":
        y, m = today.year, today.month
        for _ in range(MONTHS_SHOWN):
            end = dt.date(y + (m == 12), m % 12 + 1, 1)
            out.append((f"{y}-{m:02d}", dt.date(y, m, 1), end, due_date(doc, y, m)))
            y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    else:
        for y in range(today.year, today.year - YEARS_SHOWN, -1):
            out.append((str(y), dt.date(y, 1, 1), dt.date(y + 1, 1, 1), due_date(doc, y, 1)))
    return out[::-1]


def check(docs, records, today):
    """{doc name: [(period key, due, status, [records])]} with the statuses in the module docstring."""
    starred = {r["internal_id"] for r in records if r["mailbox"] == "Starred" and r.get("internal_id")}
    mail, seen = [], set()
    for r in records:
        if r["kind"] in mail_rules.INCOMING_KINDS and r["mailbox"] not in mail_rules.NOT_INCOMING:
            key = r.get("internal_id") or (r["mailbox"], r["uid"])
            if key not in seen:
                seen.add(key)
                mail.append({**r, "starred": r.get("internal_id") in starred})
    result = {}
    for doc in docs:
        condition = {k: doc[k] for k in mail_rules.CONDITIONS if k in doc}
        hits = [(doc_date(doc, m), m) for m in mail if mail_rules.matches(condition, m)]
        grace = dt.timedelta(days=int(doc.get("grace_days", 3)))
        since = str(doc["since"]) if "since" in doc else None
        first = since or min((d for d, _ in hits if d), default="0000-00-00")
        until = str(doc.get("until", "9999-12-31"))
        rows = []
        for key, start, end, due in periods(doc, today):
            found = sorted((m for d, m in hits if start.isoformat() <= d < end.isoformat()),
                           key=lambda m: m.get("received") or "")
            seen_found = [m for m in found if m["mailbox"] not in UNSEEN_PLACES]
            if seen_found:
                status = "ARRIVED"
            elif found:
                status = "ARRIVED?"
            elif end.isoformat() <= first or (since and due.isoformat() < since) or start.isoformat() > until:
                status = "NOT EXPECTED"
            else:
                status = "MISSING" if today > due + grace else "PENDING"
            rows.append([key, due, status, found])
        # A gap followed by a period with two or more arrivals is most likely a late delivery.
        for prev, nxt in zip(rows, rows[1:]):
            if prev[2] == "MISSING" and sum(m["mailbox"] not in UNSEEN_PLACES for m in nxt[3]) >= 2:
                prev[2] = "LATE?"
        result[doc["name"]] = [tuple(r) for r in rows]
    return result


def report(docs, result, today, snapshot):
    def where(m):
        flag = " ⚠" if m["mailbox"] in UNSEEN_PLACES else ""
        state = ("unread" if not m["seen"] else "read") + (", starred" if m["starred"] else "")
        return (f"{local_date(m)} in {m['mailbox'].removeprefix('Folders/')}{flag} ({state}): "
                f"“{(m.get('subject') or '')[:70]}”")

    problems = [(name, key) for name, rows in result.items() for key, _, status, _ in rows if status in PROBLEMS]
    out = [f"# Expected documents, {today}", "",
           f"Snapshot `{snapshot}`. **{len(problems)} problem period(s)** (MISSING, or ARRIVED? = only in "
           "Spam/Trash). ⚠ = in Spam or Trash; LATE? = probably delivered in the next period.", "",
           "| document | every | current period | last arrived | problem periods |", "|---|---|---|---|---|"]
    for doc in docs:
        rows = result[doc["name"]]
        key, due, status, found = rows[-1]
        last = next((where(f[-1]) for _, _, s, f in reversed(rows) if f), "never in the window")
        current = f"{status} (due {due})" if status != "ARRIVED" else f"arrived {where(found[-1])}"
        gaps = ", ".join(f"{k}{'' if s == 'MISSING' else ' (' + s + ')'}" for k, _, s, _ in rows if s in PROBLEMS)
        out.append(f"| {doc['name']} | {doc['every']} | {current} | {last} | {gaps or '–'} |")
    out += ["", "## Per period", ""]
    for doc in docs:
        out += [f"### {doc['name']}", ""]
        for key, due, status, found in result[doc["name"]]:
            if status == "NOT EXPECTED":
                continue
            detail = "; ".join(where(m) for m in found) or f"due {due}"
            out.append(f"- {key}: {status} {detail}")
        out.append("")
    return "\n".join(out), len(problems)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--snapshot", type=pathlib.Path, help="snapshot dir (default: latest)")
    parser.add_argument("--expected", type=pathlib.Path, default=expected_path())
    parser.add_argument("--today", default=dt.date.today().isoformat())
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # not when stdout is captured
        sys.stdout.reconfigure(encoding="utf-8")
    today = dt.date.fromisoformat(args.today)
    snapshot = args.snapshot or config.latest_snapshot()
    docs = load_expected(args.expected)
    result = check(docs, mail_rules._load_records(snapshot), today)
    text, problems = report(docs, result, today, snapshot.name)
    out = config.DATA_DIR / "reports" / f"expected-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8", newline="\n")
    print(f"expected: {out}\n{len(docs)} documents, {problems} problem period(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
