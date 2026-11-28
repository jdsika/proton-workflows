"""IMAP access to Proton Mail Bridge.

Every connection is guarded at the lowest level imaplib offers (`_command`
and `send`), so neither imaplib's public methods nor `xatom()` nor a raw
`send()` nor a staged literal can slip a command past the checks:

- `ReadOnlyIMAP4` (the default) refuses every state-changing command.
- `GatedIMAP4` is handed out only for a plan file whose SHA-256 the account
  owner has approved in a sibling `<plan>.approved` file (see
  docs/write-gate.md). Even then a fixed set of refusals stays in force, and
  every write verb must match a positive argument grammar.
"""
import base64
import binascii
import hashlib
import imaplib
import pathlib
import re
import ssl

from . import creds

_LIST_RE = re.compile(r'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.+)')

# Commands that change server state. SELECT is included because a read-write
# SELECT lets FETCH set \Seen; read-only code must use EXAMINE instead. CLOSE
# expunges the selected mailbox; use UNSELECT instead.
WRITE_COMMANDS = frozenset({
    "APPEND", "CLOSE", "COPY", "CREATE", "DELETE", "EXPUNGE", "MOVE", "RENAME", "SELECT",
    "STORE", "SUBSCRIBE", "UNSUBSCRIBE", "SETACL", "DELETEACL", "SETQUOTA", "SETMETADATA",
})

# Hard-coded refusals of a gated (writable) connection. Not configurable.
# Mailboxes that are never a source or destination of MOVE or COPY (APPEND is refused anyway).
PROTECTED_MAILBOXES = frozenset({"Trash", "Spam", "Drafts", "Sent", "All Mail"})
# Mailboxes that are never deleted or renamed.
SYSTEM_MAILBOXES = frozenset({"INBOX", "Archive", "Starred", "Folders", "Labels"} | PROTECTED_MAILBOXES)
# Only under this prefix may messages be expunged (that removes the label).
LABEL_PREFIX = "Labels/"

# Argument grammar of the write verbs (RFC 3501 syntax, as imaplib emits it).
# Explicit UIDs only: no "*" (it would address every message, planned or not)
# and no 0 (not a valid UID).
_UIDSET_RE = re.compile(r"[1-9][0-9]*(:[1-9][0-9]*)?(,[1-9][0-9]*(:[1-9][0-9]*)?)*")
_ATOM_RE = re.compile(r'[^\s"(){}%*\\\]\x00-\x1f\x7f]+')
_QUOTED_RE = re.compile(r'"(?:[^"\\\r\n]|\\["\\])*"')
# Always add or remove: a bare FLAGS would replace every flag of the message.
_STORE_OP_RE = re.compile(r"[+-]FLAGS(\.SILENT)?")
# A range like 1:4294967295 addresses every message, just as "*" would.
MAX_UIDS = 1000


def _uid_count(uidset):
    count = 0
    for part in uidset.split(","):
        lo, _, hi = part.partition(":")
        count += abs(int(hi or lo) - int(lo)) + 1
    return count
_FLAG_LIST_RE = re.compile(r"\((?:\\?[A-Za-z0-9_$.\-]+(?: \\?[A-Za-z0-9_$.\-]+)*)?\)")
_STORE_FLAGS = frozenset({"\\SEEN", "\\FLAGGED", "\\DELETED"})


class _Unknown:
    """Sentinel: a SELECT failed or was never completed; the server's selection is not known."""

    def __repr__(self):
        return "<unknown mailbox>"


UNKNOWN = _Unknown()


def _text(value):
    return value.decode("ascii", "replace") if isinstance(value, bytes) else str(value)


def _norm(name):
    # Compared leniently on purpose: a server that folded case or ignored a
    # trailing delimiter must still not reach a protected mailbox.
    return name.rstrip("/").casefold()


_PROTECTED = frozenset(_norm(n) for n in PROTECTED_MAILBOXES)
_SYSTEM = frozenset(_norm(n) for n in SYSTEM_MAILBOXES)


def command_verb(name, args):
    """Return the IMAP verb of a `_command(name, *args)` call, looking through UID.

    `name` may carry the verb itself ("MOVE"), be "UID" with the verb in
    args[0], or be a combined "UID MOVE" as xatom() allows. Anything that does
    not reduce to exactly one verb is refused as malformed.
    """
    words = _text(name).upper().split()
    if words and words[0] == "UID":
        words = words[1:] or (_text(args[0]).upper().split() if args else [])
    if len(words) != 1:
        raise PermissionError(f"malformed IMAP command {_text(name)!r}")
    return words[0]


def _split(name, args):
    """(verb, arguments after the verb) of a command call, with None args dropped.

    imaplib drops None arguments when it builds the line; doing the same here
    means a trailing None cannot hide the real last argument. Empty arguments
    and line breaks are refused for every command.
    """
    for value in (name, *args):
        if value is None:
            continue
        text = value.decode("ascii", "replace") if isinstance(value, bytes) else str(value)
        if "\r" in text or "\n" in text:
            raise PermissionError("IMAP command arguments must not contain line breaks")
        if text == "":
            raise PermissionError("IMAP command arguments must not be empty")
    verb = command_verb(name, args)
    rest = [a for a in args if a is not None]
    if rest and _text(name).upper() == "UID" and _text(rest[0]).upper() == verb:
        rest = rest[1:]
    # imaplib in newer patch releases (e.g. Python 3.13.18) turns an empty
    # argument into the quoted empty string, so that is refused too; only
    # LIST/LSUB use it, as the reference name.
    for i, value in enumerate(rest):
        if _text(value) == '""' and not (verb in ("LIST", "LSUB") and i == 0):
            raise PermissionError("IMAP command arguments must not be empty")
    return verb, rest


class GuardedIMAP4(imaplib.IMAP4):
    """IMAP4 with every outgoing command routed through `_check()`.

    Subclasses implement `_check(verb, args)` and raise PermissionError to
    refuse a command. The selected mailbox (decoded name) is tracked in
    `self.selected` and only set once the server confirmed the SELECT or
    EXAMINE with a tagged OK; after a failure it is `UNKNOWN`, after UNSELECT
    `None`. Its UIDVALIDITY is in `self.uidvalidity`.
    """

    selected = None
    uidvalidity = None
    _in_command = False
    _pending = None  # (verb, mailbox) of a sent SELECT/EXAMINE/UNSELECT/CLOSE/LOGOUT

    def _check(self, verb, args):
        raise NotImplementedError

    def _literal_allowed(self, verb):
        return False

    def _refuse(self, message):
        # append() stages its message as a pending literal before calling
        # _command; drop it so it cannot leak into the next command.
        self.literal = None
        raise PermissionError(message)

    def _command(self, name, *args):
        try:
            verb, rest = _split(name, args)
        except PermissionError:
            self.literal = None
            raise
        if self.literal is not None and (callable(self.literal) or not self._literal_allowed(verb)):
            self._refuse(f"{verb}: a staged literal is not allowed here")
        self._check(verb, rest)
        pending = None
        if verb in ("SELECT", "EXAMINE"):
            try:
                pending = (verb, mailbox_name(rest[0]) if rest else None)
            except PermissionError:
                self.literal = None
                raise
        elif verb in ("UNSELECT", "CLOSE", "LOGOUT"):
            pending = (verb, None)
        self._in_command = True
        try:
            tag = super()._command(name, *args)
        finally:
            self._in_command = False
        if pending:
            # Sent, not yet answered: until the tagged OK arrives we do not
            # know what the server has selected.
            self.selected, self.uidvalidity = UNKNOWN, None
            self._pending = pending
        return tag

    def _command_complete(self, name, tag):
        pending, self._pending = self._pending, None
        try:
            typ, data = super()._command_complete(name, tag)
        except Exception:
            if pending:
                self.selected, self.uidvalidity = UNKNOWN, None
            raise
        if pending:
            verb, mailbox = pending
            if typ != "OK":
                self.selected, self.uidvalidity = UNKNOWN, None
            elif verb in ("SELECT", "EXAMINE"):
                value = self.untagged_responses.get("UIDVALIDITY")
                self.selected = mailbox
                self.uidvalidity = int(value[0]) if value and value[0] and value[0].isdigit() else None
            else:
                self.selected, self.uidvalidity = None, None
        return typ, data

    def send(self, data):
        if not self._in_command:
            raise PermissionError("raw send() is not allowed: use the IMAP4 methods")
        return super().send(data)

    def xatom(self, name, *args):
        # Checked here as well so an unknown verb is refused before imaplib
        # registers it as a command name; _command() checks it again.
        self._check(*_split(name, args))
        return super().xatom(name, *args)

    def close(self):
        raise PermissionError("CLOSE expunges the mailbox: use unselect() instead")


class ReadOnlyIMAP4(GuardedIMAP4):
    """IMAP4 connection that refuses every state-changing command."""

    def _check(self, verb, args):
        if verb in WRITE_COMMANDS:
            self._refuse(f"read-only connection: {verb} is not allowed")


class GatedIMAP4(GuardedIMAP4):
    """Writable connection for an approved plan, with hard-coded refusals.

    Every write verb must match its argument grammar exactly; then:
    - no DELETE or RENAME of INBOX or another system mailbox,
    - EXPUNGE, CLOSE and STORE of \\Deleted only inside Labels/*,
    - no MOVE or COPY whose destination or selected source is one of (APPEND is refused)
      PROTECTED_MAILBOXES,
    - no MOVE, COPY, STORE, EXPUNGE or CLOSE unless a SELECT/EXAMINE was
      confirmed by the server (`selected` is neither None nor UNKNOWN),
    - no other write verb at all.
    """

    def _literal_allowed(self, verb):
        return False  # no tool appends messages

    def _mailbox(self, verb, arg):
        text = _text(arg)
        if not (_QUOTED_RE.fullmatch(text) or _ATOM_RE.fullmatch(text)):
            self._refuse(f"{verb}: malformed mailbox argument {text!r}")
        try:
            name = mailbox_name(text)
        except PermissionError as exc:
            self._refuse(f"{verb}: {exc}")
        # imaplib in newer patch releases (e.g. 3.13.18) quotes an argument such as '"A" "B"' into one name
        # with quotes in it; no mailbox these tools touch has one.
        if '"' in name or "\\" in name:
            self._refuse(f"{verb}: mailbox name with quote or backslash {name!r}")
        return name

    def _shape(self, verb, args, *patterns):
        if len(args) != len(patterns) or not all(p.fullmatch(_text(a)) for a, p in zip(args, patterns)):
            self._refuse(f"{verb}: arguments do not match the expected form")

    def _check(self, verb, args):
        rest = [_text(a) for a in args]
        selected = self.selected if isinstance(self.selected, str) else None
        in_labels = selected is not None and selected.startswith(LABEL_PREFIX)
        if verb in ("MOVE", "COPY", "STORE", "EXPUNGE") and rest and _UIDSET_RE.fullmatch(rest[0])                 and _uid_count(rest[0]) > MAX_UIDS:
            self._refuse(f"{verb}: more than {MAX_UIDS} UIDs in one command")
        if verb in ("MOVE", "COPY", "STORE", "EXPUNGE", "CLOSE") and selected is None:
            self._refuse(f"{verb}: no mailbox is known to be selected ({self.selected!r})")
        if verb in ("MOVE", "COPY"):
            if len(rest) != 2 or not _UIDSET_RE.fullmatch(rest[0]):
                self._refuse(f"{verb}: expected <uid set> <mailbox>")
            dest = self._mailbox(verb, rest[1])
            if _norm(dest) in _PROTECTED:
                self._refuse(f"{verb} into {dest!r} is not allowed")
            if _norm(selected) in _PROTECTED:
                self._refuse(f"{verb} out of {selected!r} is not allowed")
        elif verb == "APPEND":
            self._refuse("APPEND is not used by these tools")
        elif verb in ("DELETE", "CREATE", "SELECT", "EXAMINE"):
            if len(rest) != 1:
                self._refuse(f"{verb}: expected exactly one mailbox")
            target = self._mailbox(verb, rest[0])
            if verb == "DELETE" and _norm(target) in _SYSTEM:
                self._refuse(f"DELETE of system mailbox {target!r} is not allowed")
        elif verb == "RENAME":
            if len(rest) != 2:
                self._refuse("RENAME: expected <old mailbox> <new mailbox>")
            for target in (self._mailbox(verb, a) for a in rest):
                if _norm(target) in _SYSTEM:
                    self._refuse(f"RENAME of or onto system mailbox {target!r} is not allowed")
        elif verb == "STORE":
            self._shape(verb, rest, _UIDSET_RE, _STORE_OP_RE, _FLAG_LIST_RE)
            # Only the system flags the tools use; a keyword could mean
            # anything to a server (imaplib in e.g. 3.13.18 also wraps a bare flag
            # string in parentheses, so the list form alone proves nothing).
            flags = rest[2][1:-1].split()
            if not flags or any(f.upper() not in _STORE_FLAGS for f in flags):
                self._refuse(f"STORE: only {', '.join(sorted(_STORE_FLAGS))} may be changed, not {rest[2]!r}")
            if "\\DELETED" in rest[2].upper() and not in_labels:
                self._refuse(f"STORE \\Deleted is only allowed under {LABEL_PREFIX}, not in {selected!r}")
        elif verb == "EXPUNGE":
            # Only UID EXPUNGE of named UIDs: a plain EXPUNGE would also remove
            # other clients' \Deleted messages.
            self._shape(verb, rest, _UIDSET_RE)
            if not in_labels:
                self._refuse(f"EXPUNGE is only allowed under {LABEL_PREFIX}, not in {selected!r}")
        elif verb == "CLOSE":
            # CLOSE expunges every \Deleted message of the mailbox, also other
            # clients' ones; the tools leave a mailbox with UNSELECT.
            self._refuse("CLOSE is not used by these tools (they use UNSELECT)")
        elif verb in WRITE_COMMANDS:
            self._refuse(f"{verb} is not used by this tool")

    def uid_raw(self, command, *args):
        """UID <command> returning the tagged response (imaplib.uid() drops it)."""
        return self._simple_command("UID", command, *args)


def plan_sha256(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def verify_approval(plan, digest=None):
    """Return the plan's sha256 if `<plan>.approved` names it; else raise PermissionError.

    `digest` is the sha256 of the bytes the caller actually parsed; without it
    the file is hashed here. The approval file is written by `protonflow
    plan approve`: the approved SHA-256, then `approved`, the UTC time and a
    note. Only the SHA-256 is checked here; apply also reads the time.
    """
    plan = pathlib.Path(plan)
    approval = plan.with_name(plan.name + ".approved")
    if not plan.is_file():
        raise PermissionError(f"plan file not found: {plan}")
    if not approval.is_file():
        raise PermissionError(f"no approval file: {approval.name} (the account owner runs "
                              "`protonflow plan approve <file>`)")
    words = approval.read_text(encoding="utf-8-sig").split()
    approved = words[0].lower() if words else ""
    actual = (digest or plan_sha256(plan)).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", approved) or approved != actual:
        raise PermissionError(
            f"{plan.name}: sha256 {actual[:12]}... does not match approved {approved[:12] or '(none)'}..."
            " - approve this exact plan file before applying it")
    return actual


def connect(reason, approved_plan=None, digest=None):
    """Log in to Bridge over STARTTLS and return an IMAP4 connection.

    Without `approved_plan` the connection is read-only. With the path of a
    plan file it is writable (GatedIMAP4) only if the plan's SHA-256 (`digest`
    as computed by the caller from the bytes it parsed, else hashed here)
    matches the hash the account owner wrote into `<approved_plan>.approved`.
    """
    cls = ReadOnlyIMAP4
    if approved_plan is not None:
        verify_approval(approved_plan, digest)
        cls = GatedIMAP4
    cfg = creds.bridge_imap(reason)
    # Bridge serves a self-signed certificate on loopback only.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    conn = cls(cfg["host"], cfg["port"])
    conn.starttls(ssl_context=ctx)
    conn.login(cfg["user"], cfg["password"])
    refresh_capabilities(conn)
    return conn


def refresh_capabilities(conn):
    """Re-read CAPABILITY after login and store it on the connection.

    imaplib caches the pre-login greeting, in which Bridge advertises only
    IMAP4rev1/IDLE/ID/STARTTLS; MOVE, UIDPLUS and UNSELECT appear only after
    login. Code that checks `conn.capabilities` needs the post-login list.
    """
    typ, data = conn.capability()
    if typ == "OK" and data and data[-1]:
        conn.capabilities = tuple(_text(data[-1]).upper().split())
    return conn.capabilities


def decode_mutf7(name):
    """Decode an IMAP modified UTF-7 mailbox name (RFC 3501 5.1.3)."""
    out, i = [], 0
    while i < len(name):
        if name[i] == "&":
            j = name.index("-", i)
            if j == i + 1:
                out.append("&")
            else:
                b64 = name[i + 1:j].replace(",", "/")
                b64 += "=" * (-len(b64) % 4)
                # validate=True: characters outside the alphabet are an
                # error, not silently dropped (gluon rejects them too).
                out.append(base64.b64decode(b64, validate=True).decode("utf-16-be"))
            i = j + 1
        else:
            out.append(name[i])
            i += 1
    return "".join(out)


def encode_mutf7(name):
    """Encode a mailbox name as IMAP modified UTF-7 (RFC 3501 5.1.3)."""
    out, pending = [], []

    def flush():
        if pending:
            b64 = base64.b64encode("".join(pending).encode("utf-16-be")).decode("ascii")
            out.append("&" + b64.rstrip("=").replace("/", ",") + "-")
            pending.clear()

    for ch in name:
        if ch == "&":
            flush()
            out.append("&-")
        elif 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append(ch)
        else:
            pending.append(ch)
    flush()
    return "".join(out)


def quote(raw_name):
    """Quote a raw (still UTF-7 encoded) mailbox name for use in a command."""
    return '"' + raw_name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def mailbox_arg(name):
    """Command argument for a decoded mailbox name: UTF-7 encoded and quoted."""
    return quote(encode_mutf7(name))


def mailbox_name(arg):
    """Decoded mailbox name from a command argument (quoted or bare, str or bytes).

    Raises PermissionError when the name is not valid modified UTF-7, so a
    guard never compares against a half-decoded name.
    """
    raw = _text(arg).strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        raw = raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    try:
        name = decode_mutf7(raw)
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise PermissionError(f"undecodable mailbox name {raw!r}: {exc}") from None
    if not name or any(ord(ch) < 0x20 or ch == "\x7f" for ch in name):
        raise PermissionError(f"malformed mailbox name {raw!r}")
    return name


def list_mailboxes(conn):
    """Return [{raw, name, flags, selectable}] for every mailbox."""
    typ, data = conn.list()
    if typ != "OK":
        raise RuntimeError(f"LIST failed: {data}")
    boxes = []
    for line in data:
        match = _LIST_RE.match(line.decode("utf-8", "replace"))
        if not match:
            continue
        raw = match.group("name")
        if raw.startswith('"'):
            raw = raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        flags = match.group("flags").split()
        boxes.append({
            "raw": raw,
            "name": decode_mutf7(raw),
            "flags": flags,
            "selectable": "\\Noselect" not in flags,
        })
    return sorted(boxes, key=lambda b: b["name"].lower())


def kind(name):
    """Classify a mailbox as 'folder', 'label', 'container', 'system' or 'virtual'."""
    if name in ("Folders", "Labels"):
        return "container"
    if name.startswith("Folders/"):
        return "folder"
    if name.startswith("Labels/"):
        return "label"
    if name in ("All Mail", "Starred"):
        return "virtual"
    return "system"


def status(conn, raw_name):
    """Return (messages, unseen) for a selectable mailbox."""
    typ, data = conn.status(quote(raw_name), "(MESSAGES UNSEEN)")
    if typ != "OK":
        raise RuntimeError(f"STATUS {raw_name!r} failed: {data}")
    text = data[0].decode()
    messages = int(re.search(r"MESSAGES (\d+)", text).group(1))
    unseen = int(re.search(r"UNSEEN (\d+)", text).group(1))
    return messages, unseen


def open_mailbox(conn, raw_name, readonly=True):
    """EXAMINE (or SELECT) a mailbox; return (messages, uidvalidity)."""
    typ, data = conn.select(quote(raw_name), readonly=readonly)
    if typ != "OK":
        raise RuntimeError(f"{'EXAMINE' if readonly else 'SELECT'} {raw_name!r} failed: {data}")
    _, value = conn.response("UIDVALIDITY")
    uidvalidity = int(value[0]) if value and value[0] else None
    return int(data[0]), uidvalidity
