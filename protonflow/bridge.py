"""IMAP access to Proton Mail Bridge."""
import base64
import imaplib
import re
import ssl

from . import creds

_LIST_RE = re.compile(r'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.+)')

# Commands that change server state. SELECT is included because a read-write
# SELECT lets FETCH set \Seen; read-only code must use EXAMINE instead.
WRITE_COMMANDS = frozenset({
    "APPEND", "COPY", "CREATE", "DELETE", "EXPUNGE", "MOVE", "RENAME", "SELECT",
    "STORE", "SUBSCRIBE", "UNSUBSCRIBE", "SETACL", "DELETEACL", "SETQUOTA", "SETMETADATA",
})


class ReadOnlyIMAP4(imaplib.IMAP4):
    """IMAP4 connection that refuses every state-changing command."""

    def _command(self, name, *args):
        verb = name.upper()
        if verb == "UID" and args:
            verb = str(args[0]).upper()
        if verb in WRITE_COMMANDS:
            # append() stages its message as a pending literal before calling
            # us; drop it so it cannot leak into the next command.
            self.literal = None
            raise PermissionError(f"read-only connection: {verb} is not allowed")
        return super()._command(name, *args)


def connect(reason, writable=False):
    """Log in to Bridge over STARTTLS and return an IMAP4 connection.

    Connections are read-only unless writable=True. Only the gated apply step
    (see docs/mail.md) may ask for a writable connection.
    """
    cfg = creds.bridge_imap(reason)
    # Bridge serves a self-signed certificate on loopback only.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    conn = (imaplib.IMAP4 if writable else ReadOnlyIMAP4)(cfg["host"], cfg["port"])
    conn.starttls(ssl_context=ctx)
    conn.login(cfg["user"], cfg["password"])
    return conn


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
                out.append(base64.b64decode(b64).decode("utf-16-be"))
            i = j + 1
        else:
            out.append(name[i])
            i += 1
    return "".join(out)


def quote(raw_name):
    """Quote a raw (still UTF-7 encoded) mailbox name for use in a command."""
    return '"' + raw_name.replace("\\", "\\\\").replace('"', '\\"') + '"'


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
