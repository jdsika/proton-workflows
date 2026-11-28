"""Snapshot message headers of every mailbox into data/ (read-only).

Mailboxes are opened with EXAMINE and headers fetched with BODY.PEEK, so no
flags change. `All Mail` is skipped: it is the union of the other folders.
Output: <data dir>/snapshots/<timestamp>/{mailboxes.json,headers.jsonl}
An interrupted run leaves <timestamp>.partial, which no command reads.

Each record carries the message's UID, the mailbox's UIDVALIDITY and Bridge's
X-Pm-Internal-Id, which is what a plan needs to identify a message again.
"""
import argparse
import collections
import datetime as dt
import email
import email.header
import email.utils
import json
import pathlib
import re
import sys
import time

from . import bridge, config

# X-Pm-Internal-Id is Bridge's stable per-message id (UIDs change on move).
# Authentication-Results and X-Pm-Spam* carry Proton's verdict on the sender.
FIELDS = ("MESSAGE-ID X-PM-INTERNAL-ID FROM TO CC SUBJECT DATE LIST-ID LIST-UNSUBSCRIBE "
          "AUTHENTICATION-RESULTS X-PM-SPAMSCORE X-PM-SPAM-ACTION")
# Proton's receiving servers write their results under this authserv-id.
PROTON_AUTHSERV = "mail.protonmail.ch"
_UID_RE = re.compile(rb"UID (\d+)")
_FLAGS_RE = re.compile(rb"FLAGS \(([^)]*)\)")
_INTERNALDATE_RE = re.compile(rb'INTERNALDATE "([^"]+)"')
_DMARC_RE = re.compile(r"\bdmarc=(\w+)")
_POLICY_RE = re.compile(r"\(p=(\w+)")


def _text(value):
    if value is None:
        return None
    try:
        return str(email.header.make_header(email.header.decode_header(value))).strip()
    except Exception:
        return str(value).strip()


def _addresses(msg, name):
    values = msg.get_all(name) or []
    return [addr.lower() for _, addr in email.utils.getaddresses(values) if addr]


def _date(value):
    try:
        parsed = email.utils.parsedate_to_datetime(value)
        return parsed.astimezone(dt.timezone.utc).isoformat() if parsed else None
    except Exception:
        return None


def _received(meta):
    """INTERNALDATE (arrival at Proton) as ISO UTC, or None."""
    found = _INTERNALDATE_RE.search(meta)
    if not found:
        return None
    try:
        parsed = dt.datetime.strptime(found.group(1).decode(), "%d-%b-%Y %H:%M:%S %z")
    except ValueError:
        return None
    return parsed.astimezone(dt.timezone.utc).isoformat()


def dmarc_result(msg):
    """Proton's DMARC verdict: "pass" only if every result Proton wrote says pass.

    Anyone can put an Authentication-Results header into a message, even one
    naming Proton's server, so a single "fail" or "none" anywhere wins.
    """
    results = [r for value in _proton_results(msg) for r in _DMARC_RE.findall(value)]
    if not results:
        return None
    return "pass" if all(r == "pass" for r in results) else next(r for r in results if r != "pass")


def dmarc_policy(msg):
    """The sender domain's DMARC policy as Proton saw it ("reject", "quarantine", "none"), or None.

    Taken from the comment of Proton's first DMARC result, e.g. "(p=quarantine dis=none)".
    """
    for value in _proton_results(msg):
        if _DMARC_RE.search(value):
            found = _POLICY_RE.search(value)
            return found.group(1) if found else None
    return None


def _proton_results(msg):
    """Authentication-Results values written under Proton's authserv-id, lower-cased, top first."""
    values = (" ".join(str(v).split()).lower() for v in msg.get_all("Authentication-Results") or [])
    return [v for v in values if v.startswith(PROTON_AUTHSERV + ";")]


def _int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def parse_headers(raw):
    msg = email.message_from_bytes(raw)
    from_name, from_addr = email.utils.parseaddr(msg.get("From", ""))
    return {
        "message_id": (msg.get("Message-ID") or "").strip() or None,
        "internal_id": (msg.get("X-Pm-Internal-Id") or "").strip() or None,
        "from_addr": from_addr.lower() or None,
        "from_name": _text(from_name) or None,
        "to": _addresses(msg, "To"),
        "cc": _addresses(msg, "Cc"),
        "subject": _text(msg.get("Subject")),
        "date": _date(msg.get("Date")),
        "list_id": _text(msg.get("List-ID")),
        "bulk": bool(msg.get("List-Unsubscribe") or msg.get("List-ID")),
        "dmarc": dmarc_result(msg),
        "dmarc_policy": dmarc_policy(msg),
        "spam_score": _int(msg.get("X-Pm-Spamscore")),
        "spam_action": (msg.get("X-Pm-Spam-Action") or "").strip().lower() or None,
    }


def fetch_mailbox(conn, box, batch):
    """Yield one record per message in the mailbox; sets box["uidvalidity"]."""
    total, uidvalidity = bridge.open_mailbox(conn, box["raw"], readonly=True)
    box["uidvalidity"] = uidvalidity
    for start in range(1, total + 1, batch):
        end = min(start + batch - 1, total)
        typ, data = conn.fetch(f"{start}:{end}", f"(UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS ({FIELDS})])")
        if typ != "OK":
            raise RuntimeError(f"FETCH {box['name']!r} {start}:{end} failed: {data}")
        for i, part in enumerate(data):
            if not isinstance(part, tuple):
                continue
            # FLAGS and INTERNALDATE may arrive before or after the header literal.
            trailer = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
            meta = part[0] + b" " + trailer
            uid = _UID_RE.search(meta)
            flags = _FLAGS_RE.search(meta)
            record = parse_headers(part[1])
            record.update({
                "mailbox": box["name"],
                "kind": bridge.kind(box["name"]),
                "uid": int(uid.group(1)) if uid else None,
                "uidvalidity": uidvalidity,
                "received": _received(meta),
                "seen": bool(flags and b"\\Seen" in flags.group(1)),
            })
            yield record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=config.DATA_DIR / "snapshots", help="snapshot root directory")
    parser.add_argument("--batch", type=int, default=1000, help="messages per FETCH")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # not when stdout is captured
        sys.stdout.reconfigure(encoding="utf-8")

    final = pathlib.Path(args.out) / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    # Written under a .partial name and renamed when complete, so an
    # interrupted run is never taken for the latest snapshot.
    out = final.with_name(final.name + ".partial")
    out.mkdir(parents=True)
    conn = bridge.connect("Snapshot Proton Mail headers (read-only) to analyze folder and label structure")
    duplicates = collections.Counter()
    try:
        all_boxes = bridge.list_mailboxes(conn)
        boxes = [b for b in all_boxes if b["selectable"] and b["name"] != "All Mail"]

        def write_mailboxes():
            (out / "mailboxes.json").write_text(
                json.dumps(all_boxes, ensure_ascii=False, indent=2), encoding="utf-8")

        write_mailboxes()
        with open(out / "headers.jsonl", "w", encoding="utf-8") as fh:
            for box in boxes:
                started, count = time.monotonic(), 0
                for record in fetch_mailbox(conn, box, args.batch):
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                    count += 1
                    if record["message_id"]:
                        duplicates[(box["name"], record["message_id"])] += 1
                print(f"{box['name']:<45} {count:>7}  {time.monotonic() - started:6.1f}s", flush=True)
        write_mailboxes()  # now with uidvalidity per mailbox
    finally:
        conn.logout()
    out = out.rename(final)
    repeated = sum(1 for n in duplicates.values() if n > 1)
    if repeated:
        print(f"warning: {repeated} Message-IDs occur more than once within the same mailbox "
              "(plans must identify those messages by internal id)")
    print(f"snapshot: {out}")


if __name__ == "__main__":
    main()
