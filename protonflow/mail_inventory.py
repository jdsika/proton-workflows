"""List all folders and labels with message and unread counts (read-only)."""
import argparse
import json
import sys

from . import bridge


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # not when stdout is captured
        sys.stdout.reconfigure(encoding="utf-8")

    conn = bridge.connect("List Proton Mail folders and labels with counts (read-only inventory)")
    try:
        rows = []
        for box in bridge.list_mailboxes(conn):
            messages = unseen = None
            if box["selectable"]:
                messages, unseen = bridge.status(conn, box["raw"])
            rows.append({
                "name": box["name"],
                "kind": bridge.kind(box["name"]),
                "messages": messages,
                "unseen": unseen,
            })
    finally:
        conn.logout()

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    for row in rows:
        counts = "" if row["messages"] is None else f"{row['messages']:>7}  {row['unseen']:>6}"
        print(f"{row['kind']:<8} {row['name']:<45} {counts}")


if __name__ == "__main__":
    main()
