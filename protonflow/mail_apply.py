"""Apply an approved mail plan through the write gate, or undo it from its journal.

    protonflow plan check   <plan.json>
    protonflow plan approve <plan.json | journal.jsonl | filter.sieve> ...   (the account owner)
    protonflow plan apply   <plan.json>
    protonflow plan undo    <journal.jsonl>

Plan files are written by other tools, never by hand:
    {"plan_id": str, "created": iso, "snapshot": path, "actions": [...]}
Mailbox names are the decoded names a snapshot uses ("INBOX", "Folders/A/B").
Action types and their fields:
    create_label        {name}
    create_folder       {path}             at most 3 levels; parent must exist
    rename_folder       {path, new_path}   same parent
    reparent_folder     {path, new_path}
    move_messages       {from_mailbox, to_mailbox, messages}
    add_label           {mailbox, label, messages}      UID COPY into Labels/<label>
    remove_label        {label, messages}               expunge from Labels/<label>
    flag                {mailbox, flag, set, messages}  flag is "\\Flagged" or "\\Seen"
    delete_empty_folder {path}
    delete_empty_label  {name}
A message is {uid, uidvalidity, internal_id, message_id} as in a snapshot
taken with the current snapshot tool (older snapshots lack the ids), optionally
with "rule" (why) and, for remove_label, "folder" (where the message lives).

`check` validates a plan offline. `apply` needs `<plan>.approved` holding the
plan's sha256 (see docs/write-gate.md), re-checks every message before it is
touched, works in batches of at most 150 UIDs, stops at the first server
error and journals every completed step and every skip to
<data dir>/journal/<plan_id>-<timestamp>.jsonl. `undo` needs `<journal>.approved`
the same way, replays the journal in reverse and writes a journal of its own.

Plans must be in <data dir>/plans/, their snapshot in <data dir>/snapshots/
and journals in <data dir>/journal/ of the account selected with --env. A plan
that was undone needs an approval written after the undo.
Nothing printed here contains message contents.
"""
import argparse
import collections
import datetime as dt
import email
import hashlib
import imaplib
import json
import os
import pathlib
import re
import sys

from . import bridge, config

BATCH = 150          # UIDs per write or UID FETCH command
SCAN_BATCH = 1000    # messages per read-only FETCH when scanning a label
MAX_DEPTH = 3
FLAGS = ("\\Flagged", "\\Seen")
ID_FETCH = "(UID FLAGS BODY.PEEK[HEADER.FIELDS (X-Pm-Internal-Id Message-ID)])"
ACTION_FIELDS = {
    "create_label": {"name"},
    "create_folder": {"path"},
    "rename_folder": {"path", "new_path"},
    "reparent_folder": {"path", "new_path"},
    "move_messages": {"from_mailbox", "to_mailbox", "messages"},
    "add_label": {"mailbox", "label", "messages"},
    "remove_label": {"label", "messages"},
    "flag": {"mailbox", "flag", "set", "messages"},
    "delete_empty_folder": {"path"},
    "delete_empty_label": {"name"},
}
MESSAGE_FIELDS = {"uid", "uidvalidity", "internal_id", "message_id"}
OPTIONAL_MESSAGE_FIELDS = {"rule", "folder"}
_UID_RE = re.compile(rb"UID (\d+)")
_FLAGS_RE = re.compile(rb"FLAGS \(([^)]*)\)")


class ServerError(RuntimeError):
    """The server refused a command: apply stops here."""


# Errors that end a run with a summary; anything else is re-raised after the
# journal got its `stopped` line.
KNOWN_ERRORS = (ServerError, PermissionError, RuntimeError, OSError, imaplib.IMAP4.error)


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _stamp():
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def _uidset(uids):
    return ",".join(str(u) for u in uids)


def _batches(items):
    for i in range(0, len(items), BATCH):
        yield items[i:i + BATCH]


def _parent(name):
    return name.rpartition("/")[0]


def _folder(path):
    return "Folders/" + path


def _label(name):
    return "Labels/" + name


def _identity(message):
    return {k: message.get(k) for k in ("uid", "internal_id", "message_id")}


def _searchable(value):
    """True if the value can be sent as a quoted SEARCH argument."""
    return bool(value) and value.isascii() and value.isprintable() and '"' not in value and "\\" not in value


# --- Offline validation --------------------------------------------------------

class Checker:
    """Validate a plan without a connection: schema, hard refusals, folder bookkeeping.

    `mailboxes` is the set of mailbox names the plan was made against (from
    the snapshot) or None when unknown; then existence is only checked live.
    `located` allows messages without uid/uidvalidity (undo locates them).
    """

    def __init__(self, mailboxes=None, located=False):
        self.known = set(mailboxes) if mailboxes is not None else None
        self.located = located
        self.problems = []

    def check_plan(self, plan):
        if not isinstance(plan, dict):
            self.problems.append("plan must be a JSON object")
            return self.problems
        for key, typ in (("plan_id", str), ("created", str), ("snapshot", str), ("actions", list)):
            if not isinstance(plan.get(key), typ):
                self.problems.append(f"plan: {key} must be a {typ.__name__}")
        plan_id = plan.get("plan_id")
        if isinstance(plan_id, str) and not config.PLAN_ID_RE.fullmatch(plan_id):
            self.problems.append("plan: plan_id may only contain letters, digits, '.', '_' and '-'")
        for i, action in enumerate(plan.get("actions") or []):
            self.check_action(i, action)
        return self.problems

    def check_action(self, i, action):
        where = f"action {i}"
        if not isinstance(action, dict) or not isinstance(action.get("type"), str):
            self.problems.append(f"{where}: must be an object with a string 'type'")
            return
        typ = action["type"]
        where = f"{where} ({typ})"
        if typ not in ACTION_FIELDS:
            self.problems.append(f"{where}: unknown action type")
            return
        missing = sorted(ACTION_FIELDS[typ] - set(action))
        unknown = sorted(set(action) - ACTION_FIELDS[typ] - {"type", "note"})
        if missing or unknown:
            self.problems.append(f"{where}: missing fields {missing}, unknown fields {unknown}")
            return
        getattr(self, "_check_" + typ)(where, action)

    # Bookkeeping of mailboxes as the plan creates, renames and deletes them.
    def _exists(self, name):
        if name in ("Folders", "Labels"):
            return True  # the containers Bridge puts folders and labels under
        return None if self.known is None else name in self.known

    def _add(self, name):
        if self.known is not None:
            self.known.add(name)

    def _problem(self, where, text):
        self.problems.append(f"{where}: {text}")

    def _path_ok(self, where, path, what="path"):
        if not isinstance(path, str) or not path:
            self._problem(where, f"{what} must be a non-empty string")
            return False
        parts = path.split("/")
        if len(parts) > MAX_DEPTH:
            self._problem(where, f"{what} {path!r} has {len(parts)} levels (max {MAX_DEPTH})")
            return False
        if any(not p or p != p.strip() for p in parts):
            self._problem(where, f"{what} {path!r} has an empty or padded segment")
            return False
        return True

    def _label_ok(self, where, name):
        if not isinstance(name, str) or not name or name != name.strip() or "/" in name:
            self._problem(where, "label must be a non-empty name without '/'")
            return False
        return True

    def _mailbox_ok(self, where, name, role, allow_labels=False):
        if not isinstance(name, str) or not name:
            self._problem(where, f"{role} must be a non-empty string")
            return False
        if name in bridge.PROTECTED_MAILBOXES:
            self._problem(where, f"{role} {name!r} is never touched")
            return False
        k = bridge.kind(name)
        if k in ("container", "virtual"):
            self._problem(where, f"{role} {name!r} is not a real mailbox")
            return False
        if k == "label" and not allow_labels:
            self._problem(where, f"{role} {name!r} is a label: use add_label/remove_label")
            return False
        if self._exists(name) is False:
            self._problem(where, f"{role} {name!r} does not exist in the snapshot or earlier in the plan")
            return False
        return True

    def _messages_ok(self, where, messages):
        if not isinstance(messages, list) or not messages:
            self._problem(where, "messages must be a non-empty list")
            return False
        ok, uids = True, set()
        for j, m in enumerate(messages):
            at = f"{where} message {j}"
            if not isinstance(m, dict):
                self._problem(at, "must be an object")
                ok = False
                continue
            unknown = sorted(set(m) - MESSAGE_FIELDS - OPTIONAL_MESSAGE_FIELDS)
            missing = sorted(MESSAGE_FIELDS - set(m))
            if unknown or missing:
                self._problem(at, f"missing fields {missing}, unknown fields {unknown}")
                ok = False
                continue
            for key in ("uid", "uidvalidity"):
                value = m[key]
                if value is None and self.located:
                    continue
                if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                    self._problem(at, f"{key} must be a positive integer")
                    ok = False
            for key in ("internal_id", "message_id", "rule", "folder"):
                if m.get(key) is not None and not isinstance(m[key], str):
                    self._problem(at, f"{key} must be a string or null")
                    ok = False
            if not (m.get("internal_id") or m.get("message_id")):
                self._problem(at, "needs internal_id or message_id")
                ok = False
            if m.get("uid") is not None:
                if m["uid"] in uids:
                    self._problem(at, f"uid {m['uid']} listed twice")
                    ok = False
                uids.add(m["uid"])
        return ok

    def _check_create_label(self, where, a):
        if not self._label_ok(where, a["name"]):
            return
        if self._exists(_label(a["name"])):
            self._problem(where, f"label {a['name']!r} already exists")
        self._add(_label(a["name"]))

    def _check_create_folder(self, where, a):
        if not self._path_ok(where, a["path"]):
            return
        name = _folder(a["path"])
        if self._exists(name):
            self._problem(where, f"folder {a['path']!r} already exists")
        elif self._exists(_parent(name)) is False:
            self._problem(where, f"parent of {a['path']!r} does not exist in the snapshot or earlier in the plan")
        self._add(name)

    def _check_rename_folder(self, where, a):
        if not (self._path_ok(where, a["path"]) and self._path_ok(where, a["new_path"], "new_path")):
            return
        if _parent(a["path"]) != _parent(a["new_path"]):
            self._problem(where, "rename_folder keeps the parent: use reparent_folder")
            return
        self._rename(where, a["path"], a["new_path"])

    def _check_reparent_folder(self, where, a):
        if not (self._path_ok(where, a["path"]) and self._path_ok(where, a["new_path"], "new_path")):
            return
        if a["new_path"].startswith(a["path"] + "/"):
            self._problem(where, f"cannot move {a['path']!r} into itself")
            return
        self._rename(where, a["path"], a["new_path"])

    def _rename(self, where, path, new_path):
        old, new = _folder(path), _folder(new_path)
        if old == new:
            self._problem(where, "new_path equals path")
            return
        if self.known is None:
            return
        if old not in self.known:
            self._problem(where, f"folder {path!r} does not exist in the snapshot or earlier in the plan")
            return
        if new in self.known:
            self._problem(where, f"folder {new_path!r} already exists")
            return
        if self._exists(_parent(new)) is False:
            self._problem(where, f"parent of {new_path!r} does not exist in the snapshot or earlier in the plan")
            return
        for name in sorted(self.known):
            if name == old or name.startswith(old + "/"):
                moved = new + name[len(old):]
                if moved.count("/") > MAX_DEPTH:
                    self._problem(where, f"{moved!r} would be deeper than {MAX_DEPTH} levels")
                self.known.remove(name)
                self.known.add(moved)

    def _check_delete(self, where, name, what):
        if self.known is None:
            return
        if name not in self.known:
            self._problem(where, f"{what} does not exist in the snapshot or earlier in the plan")
        elif any(n.startswith(name + "/") for n in self.known):
            self._problem(where, f"{what} has children")
        self.known.discard(name)

    def _check_delete_empty_folder(self, where, a):
        if self._path_ok(where, a["path"]):
            self._check_delete(where, _folder(a["path"]), f"folder {a['path']!r}")

    def _check_delete_empty_label(self, where, a):
        if self._label_ok(where, a["name"]):
            self._check_delete(where, _label(a["name"]), f"label {a['name']!r}")

    def _check_move_messages(self, where, a):
        src = self._mailbox_ok(where, a["from_mailbox"], "from_mailbox")
        dst = self._mailbox_ok(where, a["to_mailbox"], "to_mailbox")
        if src and dst and a["from_mailbox"] == a["to_mailbox"]:
            self._problem(where, "from_mailbox equals to_mailbox")
        self._messages_ok(where, a["messages"])

    def _check_add_label(self, where, a):
        # mailbox None only occurs in undo, where the folder is searched for.
        if a["mailbox"] is not None or not self.located:
            self._mailbox_ok(where, a["mailbox"], "mailbox")
        if self._label_ok(where, a["label"]) and self._exists(_label(a["label"])) is False:
            self._problem(where, f"label {a['label']!r} does not exist in the snapshot or earlier in the plan")
        self._messages_ok(where, a["messages"])

    def _check_remove_label(self, where, a):
        if self._label_ok(where, a["label"]) and self._exists(_label(a["label"])) is False:
            self._problem(where, f"label {a['label']!r} does not exist in the snapshot or earlier in the plan")
        self._messages_ok(where, a["messages"])

    def _check_flag(self, where, a):
        self._mailbox_ok(where, a["mailbox"], "mailbox", allow_labels=True)
        if a["flag"] not in FLAGS:
            self._problem(where, f"flag must be one of {list(FLAGS)}")
        if not isinstance(a["set"], bool):
            self._problem(where, "set must be true or false")
        self._messages_ok(where, a["messages"])


def snapshot_mailboxes(plan):
    """Mailbox names recorded in the plan's snapshot, or None if unavailable."""
    path = pathlib.Path(plan.get("snapshot") or "")
    if not path.is_absolute():
        path = config.REPO_ROOT / path
    try:
        boxes = json.loads((path / "mailboxes.json").read_text(encoding="utf-8"))
        return {b["name"] for b in boxes}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def summarize(actions):
    """Per-action-type counts as printable lines."""
    counts, messages = collections.Counter(), collections.Counter()
    for a in actions:
        counts[a["type"]] += 1
        messages[a["type"]] += len(a.get("messages") or [])
    return [f"  {t:<20} {counts[t]:>5} actions" + (f"  {messages[t]:>7} messages" if messages[t] else "")
            for t in sorted(counts)]


# --- Journal -------------------------------------------------------------------

class Journal:
    """Append-only JSON lines; each line is flushed to disk before returning."""

    def __init__(self, path):
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a", encoding="utf-8", newline="\n")

    def write(self, record):
        self.fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.fh.flush()
        os.fsync(self.fh.fileno())

    def close(self):
        self.fh.close()


def journal_path(plan_id, suffix=""):
    """A new file under <data dir>/journal/ that does not exist yet."""
    base = config.DATA_DIR / "journal" / f"{plan_id}{suffix}-{_stamp()}"
    # Not with_suffix(): a plan id such as "v1.2" would lose its ".2".
    path, n = base.with_name(base.name + ".jsonl"), 1
    while path.exists():
        n += 1
        path = base.with_name(f"{base.name}-{n}.jsonl")
    return path


def _in_account(path, what, folder):
    """Refuse a plan, snapshot or journal outside its folder in this account's data folder.

    A plan does not name its account; its location does. Another account's
    data folder can lie inside this one (`data/work` inside `data`), so the
    path must continue with the folder for its kind: plans/, snapshots/ or
    journal/.
    """
    try:
        rel = pathlib.Path(path).resolve().relative_to(config.DATA_DIR.resolve())
    except ValueError:
        rel = None
    if rel is None or len(rel.parts) < 2 or rel.parts[0] != folder:
        raise PermissionError(f"{what} {path} is not in {config.DATA_DIR / folder}: "
                              "use the --env of the account it was made for")


ACCOUNT_FOLDERS = ("plans", "snapshots", "journal")


def _journal_headers():
    """(path, header, sha256) of every journal of this account."""
    folder = config.DATA_DIR / "journal"
    for path in sorted(folder.glob("*.jsonl")) if folder.is_dir() else []:
        try:
            raw = path.read_bytes()
            header = json.loads(raw.split(b"\n", 1)[0] or b"{}")
        except (OSError, ValueError):
            continue
        if isinstance(header, dict):
            yield path, header, hashlib.sha256(raw).hexdigest()


def _undone_since(digest):
    """Start times of undos that reversed an apply of the plan with this sha256.

    Matched by the hashes the journals record, not by paths or file times,
    which depend on the working directory and change when data is copied.
    """
    applied, undos = set(), []
    for _, header, sha in _journal_headers():
        if header.get("mode") == "apply" and header.get("plan_sha256") == digest:
            applied.add(sha)
        elif header.get("mode") == "undo":
            undos.append(header)
    # An undo records the plan's hash itself, so a moved or deleted apply
    # journal does not hide it; older undo journals match through undo_of_sha256.
    return [h.get("started") or "" for h in undos
            if h.get("plan_sha256") == digest or h.get("undo_of_sha256") in applied]


def _approved_at(approval):
    """The time written into an approval file, or None unless it carries a time zone
    (date-only, older or hand-written files cannot be ordered against an undo)."""
    words = approval.read_text(encoding="utf-8-sig").split()
    try:
        stamp = dt.datetime.fromisoformat(words[2]) if len(words) > 2 and words[1] == "approved" else None
    except ValueError:
        return None
    return stamp if stamp is not None and stamp.tzinfo is not None else None


def _undo_time(started):
    try:
        stamp = dt.datetime.fromisoformat(started)
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else None


def read_journal(path):
    """(header, records, sha256 of the bytes that were parsed)."""
    raw = pathlib.Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    lines = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    if (not lines or not all(isinstance(line, dict) for line in lines)
            or lines[0].get("kind") != "protonflow-journal" or not isinstance(lines[0].get("plan_id"), str)):
        raise ValueError(f"{path}: not a protonflow journal")
    return lines[0], lines[1:], digest


# --- Executing actions ----------------------------------------------------------

def _parse_fetch(data):
    """{uid: {internal_id, message_id, flags}} from a FETCH response with the ID_FETCH items."""
    found = {}
    for i, part in enumerate(data or []):
        if not isinstance(part, tuple):
            continue
        # FLAGS may arrive before or after the header literal.
        trailer = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
        meta = part[0] + b" " + trailer
        uid, flags = _UID_RE.search(meta), _FLAGS_RE.search(meta)
        if not uid:
            continue
        msg = email.message_from_bytes(part[1])
        found[int(uid.group(1))] = {
            "internal_id": (msg.get("X-Pm-Internal-Id") or "").strip() or None,
            "message_id": (msg.get("Message-ID") or "").strip() or None,
            "flags": set(flags.group(1).decode("ascii", "replace").split()) if flags else set(),
        }
    return found


class Applier:
    """Run plan actions on a gated connection, journaling each completed step.

    With `locate=True` (undo) messages whose uid is unknown or stale are
    located by X-Pm-Internal-Id; Message-ID is searched only for messages
    that have no internal id, and only a unique match counts.
    """

    def __init__(self, conn, journal, locate=False):
        self.conn, self.journal, self.locate = conn, journal, locate
        self.done = collections.Counter()
        self.skipped = collections.Counter()
        self.messages_done = collections.Counter()
        self.messages_skipped = collections.Counter()
        self._boxes = None

    def run(self, index, action):
        getattr(self, "do_" + action["type"])(index, action)

    # --- helpers
    def mailboxes(self, refresh=False):
        if self._boxes is None or refresh:
            self._boxes = {b["name"]: b for b in bridge.list_mailboxes(self.conn)}
        return self._boxes

    def _exists(self, name):
        if name in ("Folders", "Labels"):
            return True  # the containers Bridge puts folders and labels under
        return name in self.mailboxes() or name in self.mailboxes(refresh=True)

    def _ok(self, what, result):
        typ, data = result
        if typ != "OK":
            raise ServerError(f"{what}: {typ} {data}")
        return data

    def _record(self, index, action, status, **extra):
        rec = {"ts": _now(), "index": index, "type": action["type"], "status": status}
        rec.update({k: v for k, v in action.items() if k not in ("type", "messages")})
        rec.update(extra)
        self.journal.write(rec)
        (self.done if status == "done" else self.skipped)[action["type"]] += 1

    def _skip_messages(self, index, action, skipped):
        if skipped:
            self.messages_skipped[action["type"]] += len(skipped)
            self._record(index, action, "skipped",
                         messages=[{**_identity(m), "reason": reason} for m, reason in skipped])

    def _done_messages(self, index, action, messages, **extra):
        self.messages_done[action["type"]] += len(messages)
        self._record(index, action, "done", messages=messages, **extra)

    def _unselect(self):
        """UNSELECT only when a mailbox is open (a skipped action may never have opened one)."""
        if getattr(self.conn, "state", None) == "SELECTED":
            self.conn.unselect()

    def _open(self, name, readonly):
        total, uidvalidity = bridge.open_mailbox(self.conn, bridge.encode_mutf7(name), readonly=readonly)
        return total, uidvalidity

    def _fetch_identities(self, uids):
        """{uid: {internal_id, message_id, flags}} for the UIDs present in the mailbox."""
        if not uids:
            return {}
        return _parse_fetch(self._ok("UID FETCH", self.conn.uid("FETCH", _uidset(uids), ID_FETCH)))

    def _search(self, criteria):
        """UIDs matching the SEARCH criteria, or None when the server refused the search."""
        typ, data = self.conn.uid("SEARCH", *criteria)
        if typ != "OK":
            return None
        return [int(u) for u in (data[0] or b"").split()]

    def _locate_many(self, messages):
        """{index: (uid, identity)} for messages found exactly once in the selected mailbox, else {index: reason}.

        One `UID SEARCH OR HEADER ... HEADER ...` per batch of ids, then a UID
        FETCH of the hits to compare the ids exactly (servers may match
        substrings). Message-ID is searched only for messages without an
        internal id. A refused search skips the batch; nothing is guessed.
        """
        result = {}
        for key, header in (("internal_id", "X-Pm-Internal-Id"), ("message_id", "Message-ID")):
            group = [(i, m) for i, m in enumerate(messages)
                     if m.get(key) and (key == "internal_id" or not m.get("internal_id"))]
            for i, m in group:
                if not _searchable(m[key]):
                    result[i] = f"{header} cannot be searched for"
            group = [(i, m) for i, m in group if i not in result]
            for batch in _batches(group):
                terms = [["HEADER", header, bridge.quote(m[key])] for _, m in batch]
                criteria = terms[-1]
                for term in reversed(terms[:-1]):
                    criteria = ["OR", *term, *criteria]
                uids = self._search(criteria)
                if uids is None:
                    result.update({i: "search refused by the server" for i, _ in batch})
                    continue
                idents = {}
                for uid_batch in _batches(uids):
                    idents.update(self._fetch_identities(uid_batch))
                by_value = collections.defaultdict(list)
                for uid, ident in idents.items():
                    by_value[ident[key]].append(uid)
                for i, m in batch:
                    hits = by_value.get(m[key], [])
                    result[i] = (hits[0], idents[hits[0]]) if len(hits) == 1 else f"{header} matched {len(hits)} messages"
        for i in range(len(messages)):
            result.setdefault(i, "no internal id or Message-ID to search for")
        return result

    @staticmethod
    def _same(message, ident):
        if message.get("internal_id"):
            return ident["internal_id"] == message["internal_id"]
        return bool(message.get("message_id")) and ident["message_id"] == message["message_id"]

    def _resolve(self, mailbox, messages, readonly):
        """Open the mailbox and verify every message is still what the plan says.

        Returns (uidvalidity, ok, skipped): ok = [(uid, message, current)],
        skipped = [(message, reason)]. Nothing is guessed: a message is only
        used when the fetched identity matches, or (undo) a search finds it
        exactly once.
        """
        if self._exists(mailbox) is False:
            # The mailbox is gone (e.g. an undo replayed after the folder was
            # deleted): nothing to verify, nothing to touch. Skip, don't stop.
            return None, [], [(m, f"mailbox {mailbox!r} does not exist") for m in messages]
        _, uidvalidity = self._open(mailbox, readonly)
        ok, skipped, verify, locate = [], [], [], []
        for m in messages:
            if m.get("uid") and m.get("uidvalidity") == uidvalidity:
                verify.append(m)
            elif self.locate:
                locate.append((m, "no usable uid"))
            else:
                skipped.append((m, f"uidvalidity changed ({m.get('uidvalidity')} -> {uidvalidity})"))
        for batch in _batches(verify):
            found = self._fetch_identities([m["uid"] for m in batch])
            for m in batch:
                ident = found.get(m["uid"])
                if ident and self._same(m, ident):
                    ok.append((m["uid"], m, ident))
                else:
                    reason = "not at that uid any more" if ident is None else "a different message is at that uid"
                    (locate if self.locate else skipped).append((m, reason))
        if locate:
            located = self._locate_many([m for m, _ in locate])
            for i, (m, reason) in enumerate(locate):
                hit = located.get(i)
                if isinstance(hit, tuple):
                    ok.append((hit[0], m, hit[1]))
                else:
                    skipped.append((m, hit or reason))
        # Ascending UIDs: Bridge's COPYUID pairs source and destination UIDs
        # correctly only for an ascending source set.
        ok.sort(key=lambda item: item[0])
        return uidvalidity, ok, skipped

    def _copyuid(self, source_uids):
        """(destination uidvalidity, {source uid: destination uid}) from the last COPYUID response.

        Total: any missing or malformed response yields (None, {}).
        """
        value = self.conn.untagged_responses.pop("COPYUID", None)
        try:
            uidvalidity, src, dst = value[-1].decode("ascii").split()[:3]
            uidvalidity, src, dst = int(uidvalidity), _expand(src), _expand(dst)
        except Exception:
            return None, {}
        if len(src) != len(dst) or set(src) != set(source_uids):
            return uidvalidity, {}
        return uidvalidity, dict(zip(src, dst))

    def _label_contents(self, label):
        """(internal ids, Message-IDs) of every message currently in the label (EXAMINE, batched FETCH)."""
        total, _ = self._open(label, readonly=True)
        internal, mids = set(), set()
        for start in range(1, total + 1, SCAN_BATCH):
            end = min(start + SCAN_BATCH - 1, total)
            for ident in _parse_fetch(self._ok("FETCH", self.conn.fetch(f"{start}:{end}", ID_FETCH))).values():
                if ident["internal_id"]:
                    internal.add(ident["internal_id"])
                if ident["message_id"]:
                    mids.add(ident["message_id"])
        self._unselect()
        return internal, mids

    # --- message actions
    def do_move_messages(self, index, action):
        if not self._exists(action["to_mailbox"]):
            self._record(index, action, "skipped", reason=f"to_mailbox {action['to_mailbox']!r} does not exist")
            self.messages_skipped[action["type"]] += len(action["messages"])
            return
        uidvalidity, ok, skipped = self._resolve(action["from_mailbox"], action["messages"], readonly=False)
        self._skip_messages(index, action, skipped)
        dest = bridge.mailbox_arg(action["to_mailbox"])
        for batch in _batches(ok):
            uids = [uid for uid, _, _ in batch]
            self.conn.untagged_responses.pop("COPYUID", None)
            self._ok("UID MOVE", self.conn.uid_raw("MOVE", _uidset(uids), dest))
            dest_uidvalidity, mapping = self._copyuid(uids)
            self._done_messages(index, action, [{**_identity(m), "uid": uid, "dest_uid": mapping.get(uid)}
                                                for uid, m, _ in batch],
                                uidvalidity=uidvalidity, dest_uidvalidity=dest_uidvalidity)
        self._unselect()

    def do_add_label(self, index, action):
        if action["mailbox"] is None:  # undo of remove_label without a known folder
            for folder, group in self._place(action["messages"]).items():
                if folder is None:
                    self._skip_messages(index, action, [(m, "not found in any folder outside Sent, Trash, Spam "
                                                           "and Drafts (those are never touched)") for m in group])
                else:
                    self.do_add_label(index, {**action, "mailbox": folder, "messages": group})
            return
        label = _label(action["label"])
        if not self._exists(label):
            self._record(index, action, "skipped", reason=f"label {action['label']!r} does not exist")
            self.messages_skipped[action["type"]] += len(action["messages"])
            return
        # Messages that already carry the label are skipped, so undo never
        # strips a label the user had before.
        internal, mids = self._label_contents(label)

        def labelled(ident):
            if ident["internal_id"]:
                return ident["internal_id"] in internal
            return bool(ident["message_id"]) and ident["message_id"] in mids

        # Bridge refuses UID COPY from a mailbox opened with EXAMINE ("the
        # mailbox is read-only"), so the source is opened read-write.
        uidvalidity, ok, skipped = self._resolve(action["mailbox"], action["messages"], readonly=False)
        skipped += [(m, "already labelled") for _, m, ident in ok if labelled(ident)]
        ok = [item for item in ok if not labelled(item[2])]
        self._skip_messages(index, action, skipped)
        for batch in _batches(ok):
            uids = [uid for uid, _, _ in batch]
            self.conn.untagged_responses.pop("COPYUID", None)
            self._ok("UID COPY", self.conn.uid_raw("COPY", _uidset(uids), bridge.mailbox_arg(label)))
            dest_uidvalidity, mapping = self._copyuid(uids)
            self._done_messages(index, action, [{**_identity(m), "uid": uid, "dest_uid": mapping.get(uid)}
                                                for uid, m, _ in batch],
                                uidvalidity=uidvalidity, dest_uidvalidity=dest_uidvalidity)
        self._unselect()

    def do_remove_label(self, index, action):
        if "UIDPLUS" not in getattr(self.conn, "capabilities", ()):
            # A plain EXPUNGE would also remove other clients' \Deleted messages.
            raise ServerError("UIDPLUS missing: cannot expunge only the planned UIDs")
        label = _label(action["label"])
        if not self._exists(label):
            self._record(index, action, "skipped", reason=f"label {action['label']!r} does not exist")
            self.messages_skipped[action["type"]] += len(action["messages"])
            return
        uidvalidity, ok, skipped = self._resolve(label, action["messages"], readonly=False)
        self._skip_messages(index, action, skipped)
        for batch in _batches(ok):
            uids = [uid for uid, _, _ in batch]
            self._ok("UID STORE", self.conn.uid("STORE", _uidset(uids), "+FLAGS.SILENT", "(\\Deleted)"))
            typ, data = self.conn.uid("EXPUNGE", _uidset(uids))
            if typ != "OK":
                # Leave no \Deleted behind for another client's CLOSE/EXPUNGE to act on.
                try:
                    self.conn.uid("STORE", _uidset(uids), "-FLAGS.SILENT", "(\\Deleted)")
                except Exception:
                    pass
                raise ServerError(f"UID EXPUNGE: {typ} {data}")
            self._done_messages(index, action, [{**_identity(m), "uid": uid, "folder": m.get("folder")}
                                                for uid, m, _ in batch], uidvalidity=uidvalidity)
        self._unselect()

    def do_flag(self, index, action):
        uidvalidity, ok, skipped = self._resolve(action["mailbox"], action["messages"], readonly=False)
        wanted = action["set"]
        changes = [(uid, m) for uid, m, ident in ok if (action["flag"] in ident["flags"]) != wanted]
        skipped += [(m, "flag already " + ("set" if wanted else "clear"))
                    for uid, m, ident in ok if (action["flag"] in ident["flags"]) == wanted]
        self._skip_messages(index, action, skipped)
        for batch in _batches(changes):
            uids = [uid for uid, _ in batch]
            self._ok("UID STORE", self.conn.uid("STORE", _uidset(uids),
                                                  ("+" if wanted else "-") + "FLAGS.SILENT", f"({action['flag']})"))
            self._done_messages(index, action, [{**_identity(m), "uid": uid} for uid, m in batch],
                                uidvalidity=uidvalidity)
        self._unselect()

    def _place(self, messages):
        """{folder: [messages]} by searching every folder; None for the ones not found."""
        pending = list(messages)
        placed = collections.defaultdict(list)
        candidates = [name for name, box in self.mailboxes(refresh=True).items()
                      if bridge.kind(name) in ("system", "folder") and name not in bridge.PROTECTED_MAILBOXES
                      and box["selectable"]]
        for folder in candidates:
            if not pending:
                break
            self._open(folder, readonly=True)
            located = self._locate_many(pending)
            self._unselect()
            still = []
            for i, m in enumerate(pending):
                (placed[folder] if isinstance(located.get(i), tuple) else still).append(m)
            pending = still
        placed[None] = pending
        return placed

    # --- folder and label actions (journal first, then refresh the LIST cache)
    def _create(self, index, action, name, what):
        if self._exists(name):
            self._record(index, action, "skipped", reason=f"{what} already exists")
            return
        if not self._exists(_parent(name)):
            self._record(index, action, "skipped", reason=f"parent of {what} does not exist")
            return
        self._ok("CREATE", self.conn.create(bridge.mailbox_arg(name)))
        self._record(index, action, "done")
        self.mailboxes(refresh=True)

    def do_create_folder(self, index, action):
        self._create(index, action, _folder(action["path"]), f"folder {action['path']!r}")

    def do_create_label(self, index, action):
        self._create(index, action, _label(action["name"]), f"label {action['name']!r}")

    def _rename(self, index, action):
        old, new = _folder(action["path"]), _folder(action["new_path"])
        if not self._exists(old):
            self._record(index, action, "skipped", reason=f"folder {action['path']!r} does not exist")
            return
        if self._exists(new):
            self._record(index, action, "skipped", reason=f"folder {action['new_path']!r} already exists")
            return
        if not self._exists(_parent(new)):
            self._record(index, action, "skipped", reason=f"parent of {action['new_path']!r} does not exist")
            return
        self._ok("RENAME", self.conn.rename(bridge.mailbox_arg(old), bridge.mailbox_arg(new)))
        self._record(index, action, "done")
        self.mailboxes(refresh=True)

    do_rename_folder = _rename
    do_reparent_folder = _rename

    def _delete_empty(self, index, action, name, what):
        if not self._exists(name):
            self._record(index, action, "skipped", reason=f"{what} does not exist")
            return
        if any(n.startswith(name + "/") for n in self.mailboxes()):
            self._record(index, action, "skipped", reason=f"{what} has children")
            return
        messages, _ = bridge.status(self.conn, bridge.encode_mutf7(name))
        if messages:
            self._record(index, action, "skipped", reason=f"{what} is not empty ({messages} messages)")
            return
        self._ok("DELETE", self.conn.delete(bridge.mailbox_arg(name)))
        self._record(index, action, "done")
        self.mailboxes(refresh=True)

    def do_delete_empty_folder(self, index, action):
        self._delete_empty(index, action, _folder(action["path"]), f"folder {action['path']!r}")

    def do_delete_empty_label(self, index, action):
        self._delete_empty(index, action, _label(action["name"]), f"label {action['name']!r}")


def _expand(uidset):
    uids = []
    for part in uidset.split(","):
        lo, _, hi = part.partition(":")
        uids.extend(range(int(lo), int(hi or lo) + 1))
    return uids


# --- Undo ----------------------------------------------------------------------

def invert(record):
    """Inverse action(s) for one 'done' journal line."""
    typ, msgs = record["type"], record.get("messages") or []
    if typ == "move_messages":
        return [{"type": "move_messages", "from_mailbox": record["to_mailbox"], "to_mailbox": record["from_mailbox"],
                 "messages": [{**_identity(m), "uid": m.get("dest_uid"), "uidvalidity": record.get("dest_uidvalidity")}
                              for m in msgs]}]
    if typ == "add_label":
        return [{"type": "remove_label", "label": record["label"],
                 "messages": [{**_identity(m), "uid": m.get("dest_uid"), "uidvalidity": record.get("dest_uidvalidity"),
                               "folder": record["mailbox"]} for m in msgs]}]
    if typ == "remove_label":
        # The folder is searched at undo time (mailbox None): a later plan may
        # have moved the message, and one in Sent, Trash, Spam or Drafts is
        # never touched, so it is skipped with a reason instead of failing the
        # whole undo.
        return [{"type": "add_label", "mailbox": None, "label": record["label"],
                 "messages": [{**_identity(m), "uid": None, "uidvalidity": None} for m in msgs]}]
    if typ == "flag":
        return [{"type": "flag", "mailbox": record["mailbox"], "flag": record["flag"], "set": not record["set"],
                 "messages": [{**_identity(m), "uidvalidity": record.get("uidvalidity")} for m in msgs]}]
    if typ in ("rename_folder", "reparent_folder"):
        return [{"type": typ, "path": record["new_path"], "new_path": record["path"]}]
    if typ == "create_folder":
        return [{"type": "delete_empty_folder", "path": record["path"]}]
    if typ == "create_label":
        return [{"type": "delete_empty_label", "name": record["name"]}]
    if typ == "delete_empty_folder":
        return [{"type": "create_folder", "path": record["path"]}]
    if typ == "delete_empty_label":
        return [{"type": "create_label", "name": record["name"]}]
    raise ValueError(f"cannot undo action type {typ!r}")


def inverse_actions(records):
    actions = []
    for record in reversed(records):
        if record.get("status") == "done":
            actions.extend(invert(record))
    return actions


# --- Commands ------------------------------------------------------------------

def load_plan(path):
    """(plan, problems, snapshot known?, sha256 of the bytes that were parsed).

    The bytes are read once; the same bytes are hashed and parsed, so the
    approval binds exactly the plan that runs.
    """
    raw = pathlib.Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    plan = json.loads(raw)
    checker = Checker(snapshot_mailboxes(plan) if isinstance(plan, dict) else None)
    return plan, checker.check_plan(plan), checker.known is not None, digest


def _approval_status(path, digest):
    try:
        bridge.verify_approval(path, digest)
        return "approved: yes"
    except PermissionError as exc:
        return f"approved: no ({exc})"


def cmd_check(args):
    if args.plan.suffix in (".sieve", ".jsonl"):
        # Filters and undo journals: the same explanation the owner approves.
        from . import approval
        item = approval.Item(args.plan)
        print(item.text())
        print("check: FAILED" if item.problems else "check: OK")
        if not item.problems:
            print(_approval_status(args.plan, item.digest))
        return 1 if item.problems else 0
    plan, problems, verified, digest = load_plan(args.plan)
    if isinstance(plan, dict) and isinstance(plan.get("actions"), list):
        print(f"plan {plan.get('plan_id')}: {len(plan['actions'])} actions")
        print("\n".join(summarize([a for a in plan["actions"] if isinstance(a, dict) and "type" in a])))
    if not verified:
        print("warning: snapshot mailboxes.json not found; mailbox existence is only checked at apply time")
    for p in problems:
        print(f"violation: {p}")
    try:
        _in_account(args.plan, "plan", "plans")
    except PermissionError as exc:
        print(f"warning: {exc}")
    print(f"sha256: {digest}")
    print("check: FAILED" if problems else "check: OK")
    if not problems:
        print(_approval_status(args.plan, digest))
    return 1 if problems else 0


def cmd_approve(args, ask=input, interactive=None):
    """The account owner approves plans, journals or filters (see protonflow/approval.py)."""
    from . import approval
    return approval.run(args.files, terminal=args.terminal, ask=ask, interactive=interactive)


def execute(conn, journal, actions, locate):
    """Run actions until the first error; print the outcome. Returns an exit code.

    Known errors end with a summary; anything unexpected is re-raised after
    the journal got its `stopped` line, so no completed step goes unrecorded.
    """
    applier = Applier(conn, journal, locate=locate)
    error = None
    try:
        for index, action in enumerate(actions):
            applier.run(index, action)
    except Exception as exc:
        error = exc
        journal.write({"ts": _now(), "status": "stopped", "error": f"{type(exc).__name__}: {exc}"})
        if not isinstance(exc, KNOWN_ERRORS):
            print(f"journal: {journal.path}")
            raise
    finally:
        try:
            conn.logout()
        except Exception:
            pass
        journal.close()
    for typ in sorted(set(applier.done) | set(applier.skipped)):
        line = f"  {typ:<20} done {applier.done[typ]:>5}  skipped {applier.skipped[typ]:>5}"
        if applier.messages_done[typ] or applier.messages_skipped[typ]:
            line += f"  messages done {applier.messages_done[typ]:>7}  skipped {applier.messages_skipped[typ]:>7}"
        print(line)
    print(f"journal: {journal.path}")
    print(f"journal sha256: {bridge.plan_sha256(journal.path)}  (approve this to undo)")
    if error:
        print(f"stopped at the first error: {error}")
        return 1
    return 2 if sum(applier.skipped.values()) + sum(applier.messages_skipped.values()) else 0


def cmd_apply(args):
    plan, problems, verified, digest = load_plan(args.plan)
    if problems:
        for p in problems:
            print(f"violation: {p}")
        print("apply: refused, the plan does not pass check")
        return 1
    if not verified:
        print("warning: snapshot mailboxes.json not found; mailbox existence is checked live only")
    _in_account(args.plan, "plan", "plans")
    if plan.get("snapshot"):
        snapshot = pathlib.Path(plan["snapshot"])
        _in_account(snapshot if snapshot.is_absolute() else config.REPO_ROOT / snapshot, "the plan's snapshot",
                    "snapshots")
    bridge.verify_approval(args.plan, digest)  # raises PermissionError
    undone = _undone_since(digest)
    if undone:
        # An undo ends what the approval allowed; applying again needs an
        # approval given after the last undo.
        approved_at = _approved_at(args.plan.with_name(args.plan.name + ".approved"))
        times = [_undo_time(s) for s in undone]
        last_undo = None if None in times else max(times)
        if approved_at is None or last_undo is None or approved_at <= last_undo:
            when = f" at {last_undo.isoformat()}" if last_undo else ""
            raise PermissionError(f"this plan was undone{when}; applying it again needs a new approval: "
                                  f"protonflow plan approve {args.plan}")
    print(f"plan {plan['plan_id']}: {len(plan['actions'])} actions, sha256 {digest[:12]}... approved")
    conn = bridge.connect(
        f"Apply approved mail plan {plan['plan_id']} ({len(plan['actions'])} actions, sha256 {digest[:12]}) "
        "through the write gate", approved_plan=args.plan, digest=digest)
    journal = Journal(journal_path(plan["plan_id"]))
    journal.write({"kind": "protonflow-journal", "mode": "apply", "plan_id": plan["plan_id"],
                   "plan": str(args.plan), "plan_sha256": digest, "started": _now()})
    return execute(conn, journal, plan["actions"], locate=False)


def cmd_undo(args):
    header, records, digest = read_journal(args.journal)
    try:
        actions = inverse_actions(records)
    except (KeyError, TypeError) as exc:
        raise ValueError(f"{args.journal}: malformed journal line ({exc})") from None
    problems = Checker(located=True).check_plan({"plan_id": header["plan_id"], "created": "", "snapshot": "",
                                                 "actions": actions})
    if problems:
        for p in problems:
            print(f"violation: {p}")
        print("undo: refused, the inverse actions do not pass check")
        return 1
    _in_account(args.journal, "journal", "journal")
    bridge.verify_approval(args.journal, digest)
    print(f"undo of {args.journal.name}: {len(actions)} inverse actions, sha256 {digest[:12]}... approved")
    print("\n".join(summarize(actions)))
    conn = bridge.connect(
        f"Undo mail plan {header['plan_id']} from journal {args.journal.name} ({len(actions)} inverse actions) "
        "through the write gate", approved_plan=args.journal, digest=digest)
    journal = Journal(journal_path(header["plan_id"], "-undo"))
    journal.write({"kind": "protonflow-journal", "mode": "undo", "plan_id": header["plan_id"],
                   "undo_of": str(args.journal), "undo_of_sha256": digest,
                   "plan_sha256": header.get("plan_sha256"), "started": _now()})
    return execute(conn, journal, actions, locate=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="validate a plan, undo journal or filter offline; show its sha256 and approval"
                   ).add_argument("plan", type=pathlib.Path)
    approve = sub.add_parser("approve", help="account owner: explain and approve plans, journals or filters "
                             "(window on the desktop, else terminal)")
    approve.add_argument("files", type=pathlib.Path, nargs="+")
    approve.add_argument("--terminal", action="store_true", help="ask in the terminal instead of a window")
    sub.add_parser("apply", help="apply an approved plan").add_argument("plan", type=pathlib.Path)
    sub.add_parser("undo", help="reverse an applied journal").add_argument("journal", type=pathlib.Path)
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # not when stdout is captured in tests
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        return {"check": cmd_check, "approve": cmd_approve, "apply": cmd_apply, "undo": cmd_undo}[args.command](args)
    except PermissionError as exc:
        print(f"refused: {exc}")
        return 1
    except (OSError, ValueError) as exc:
        print(f"error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
