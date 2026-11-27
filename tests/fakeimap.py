"""In-memory IMAP server for tests: no sockets, no Bridge.

`make_connection(cls, server)` returns an instance of `cls` (a
bridge.GuardedIMAP4 subclass) whose socket and file are the fake server, so
every command still travels through imaplib's `_command()` and the guards.
"""
import re

CRLF = b"\r\n"
CONTAINERS = ("Folders", "Labels")


def tokenize(line):
    """Split an IMAP command line into atoms, quoted strings and (...) groups."""
    tokens, i = [], 0
    while i < len(line):
        c = line[i]
        if c == " ":
            i += 1
        elif c == '"':
            j, buf = i + 1, []
            while line[j] != '"':
                if line[j] == "\\":
                    j += 1
                buf.append(line[j])
                j += 1
            tokens.append("".join(buf))
            i = j + 1
        elif c == "(":
            depth, j = 0, i
            while True:
                depth += (line[j] == "(") - (line[j] == ")")
                if depth == 0:
                    break
                j += 1
            tokens.append(line[i:j + 1])
            i = j + 1
        else:
            j = i
            while j < len(line) and line[j] != " ":
                j += 1
            tokens.append(line[i:j])
            i = j
    return tokens


def expand(uidset):
    uids = []
    for part in uidset.split(","):
        lo, _, hi = part.partition(":")
        uids.extend(range(int(lo), int(hi or lo) + 1))
    return uids


class FakeServer:
    """Mailboxes with per-UID messages {internal_id, message_id, flags}."""

    def __init__(self, capabilities=("IMAP4REV1", "UIDPLUS", "MOVE", "UNSELECT")):
        self.capabilities = capabilities
        self.boxes = {}
        self.selected = None
        self.sent = []          # every command line received
        self.fail = {}          # verb -> tagged failure text, e.g. {"UID MOVE": "NO cannot"}
        self.budget = {}        # verb -> how many more calls succeed before "NO budget exhausted"
        self.copyuid = True     # emit COPYUID responses
        # As the live journals show for Bridge: destination UIDs are assigned in
        # command order, but COPYUID reports both sets sorted, so the pairing
        # is wrong for an unsorted source set.
        self.bridge_pairing = False
        self._next_validity = 100
        self._out = bytearray()

    # --- state helpers
    def add_box(self, name, uidvalidity=None):
        self._next_validity += 1
        self.boxes[name] = {"uidvalidity": uidvalidity or self._next_validity, "next_uid": 1, "messages": {}}
        return self.boxes[name]

    def add_message(self, box, internal_id, message_id=None, flags=()):
        b = self.boxes[box]
        uid = b["next_uid"]
        b["next_uid"] += 1
        b["messages"][uid] = {"internal_id": internal_id, "message_id": message_id or f"<{internal_id}@example>",
                              "flags": set(flags)}
        return uid

    def ids(self, box):
        return [m["internal_id"] for _, m in sorted(self.boxes[box]["messages"].items())]

    # --- transport (socket + file)
    def sendall(self, data):
        self.sent.append(data)
        for line in data.split(CRLF):
            if line:
                self._out += self._handle(line.decode("utf-8", "replace"))

    def readline(self, limit=-1):
        end = self._out.find(CRLF)
        if end < 0:
            return b""
        line = bytes(self._out[:end + 2])
        del self._out[:end + 2]
        return line

    def read(self, size):
        data = bytes(self._out[:size])
        del self._out[:size]
        return data

    # Newer Pythons (3.14+) read lines and literals from the socket itself.
    recv = read

    def close(self):
        # A real socket dies with the connection; drop whatever it did not read.
        self._out.clear()
        self.selected = None

    def shutdown(self, how=None):
        self.close()

    # --- protocol
    def _handle(self, line):
        tokens = tokenize(line)
        tag, verb, args = tokens[0], tokens[1].upper(), tokens[2:]
        if verb == "UID":
            verb, args = "UID " + args[0].upper(), args[1:]
        if verb in self.fail:
            return f"{tag} {self.fail[verb]}".encode() + CRLF
        if verb in self.budget:
            if self.budget[verb] <= 0:
                return f"{tag} NO budget exhausted".encode() + CRLF
            self.budget[verb] -= 1
        handler = getattr(self, "_" + verb.replace(" ", "_").lower(), None)
        if handler is None:
            return f"{tag} BAD unknown command {verb}".encode() + CRLF
        untagged, tagged = handler(*args)
        out = b"".join(u.encode("utf-8") + CRLF if isinstance(u, str) else u for u in untagged)
        return out + f"{tag} {tagged}".encode() + CRLF

    def _capability(self):
        return [f"* CAPABILITY {' '.join(self.capabilities)}"], "OK done"

    def _noop(self):
        return [], "OK done"

    def _logout(self):
        return ["* BYE bye"], "OK done"

    def _list(self, ref, pattern):
        lines = [f'* LIST (\\Noselect \\HasChildren) "/" "{c}"' for c in CONTAINERS]
        for name in sorted(self.boxes):
            children = any(n.startswith(name + "/") for n in self.boxes)
            flag = "\\HasChildren" if children else "\\HasNoChildren"
            lines.append(f'* LIST ({flag}) "/" "{name}"')
        return lines, "OK done"

    def _status(self, name, items):
        if name not in self.boxes:
            return [], "NO [NONEXISTENT] no such mailbox"
        msgs = self.boxes[name]["messages"].values()
        unseen = sum("\\Seen" not in m["flags"] for m in msgs)
        return [f'* STATUS "{name}" (MESSAGES {len(msgs)} UNSEEN {unseen})'], "OK done"

    def _open(self, name, readonly):
        if name not in self.boxes:
            # Like gluon: a failed SELECT leaves the previous selection active.
            return [], "NO [NONEXISTENT] no such mailbox"
        self.selected = name
        self.readonly = readonly  # Bridge refuses COPY/MOVE/STORE/EXPUNGE in an EXAMINE'd mailbox
        box = self.boxes[name]
        return [f"* {len(box['messages'])} EXISTS", "* 0 RECENT", f"* OK [UIDVALIDITY {box['uidvalidity']}] ok",
                "* FLAGS (\\Seen \\Flagged \\Deleted)"], f"OK [{'READ-ONLY' if readonly else 'READ-WRITE'}] done"

    def _select(self, name):
        return self._open(name, False)

    def _examine(self, name):
        return self._open(name, True)

    def _unselect(self):
        self.selected = None
        return [], "OK done"

    def _close(self):
        return self._expunge()

    def _create(self, name):
        if name in self.boxes:
            return [], "NO already exists"
        self.add_box(name)
        return [], "OK done"

    def _delete(self, name):
        if name not in self.boxes:
            return [], "NO no such mailbox"
        del self.boxes[name]
        return [], "OK done"

    def _rename(self, old, new):
        if old not in self.boxes or new in self.boxes:
            return [], "NO cannot rename"
        for name in list(self.boxes):
            if name == old or name.startswith(old + "/"):
                self.boxes[new + name[len(old):]] = self.boxes.pop(name)
        return [], "OK done"

    def _box(self):
        return self.boxes[self.selected]

    def _seq(self, uid):
        return sorted(self._box()["messages"]).index(uid) + 1

    def _fetch_lines(self, uids):
        lines = []
        for uid in uids:
            m = self._box()["messages"].get(uid)
            if not m:
                continue
            header = f"X-Pm-Internal-Id: {m['internal_id']}\r\nMessage-ID: {m['message_id']}\r\n\r\n".encode()
            lines.append(f"* {self._seq(uid)} FETCH (UID {uid} FLAGS ({' '.join(sorted(m['flags']))}) "
                         f"BODY[HEADER.FIELDS (X-Pm-Internal-Id Message-ID)] {{{len(header)}}}".encode()
                         + CRLF + header + b")" + CRLF)
        return lines, "OK done"

    def _uid_fetch(self, uidset, items):
        return self._fetch_lines(expand(uidset))

    def _fetch(self, seqset, items):
        ordered = sorted(self._box()["messages"])
        return self._fetch_lines([ordered[seq - 1] for seq in expand(seqset) if 1 <= seq <= len(ordered)])

    def _append(self, mailbox, *rest):
        return [], "NO this fake does not store appended messages"

    def _uid_search(self, *criteria):
        """OR / HEADER search; HEADER is a case-insensitive substring match like gluon."""
        tokens = list(criteria)

        def term():
            tok = tokens.pop(0).upper()
            if tok == "OR":
                left = term()
                return left | term()
            if tok == "HEADER":
                name, value = tokens.pop(0), tokens.pop(0)
                key = {"x-pm-internal-id": "internal_id", "message-id": "message_id"}[name.lower()]
                return {uid for uid, m in self._box()["messages"].items() if value.lower() in (m[key] or "").lower()}
            raise ValueError(f"unsupported search key {tok}")

        hits = term()
        if tokens:
            raise ValueError(f"trailing search tokens {tokens}")
        return ["* SEARCH" + "".join(f" {uid}" for uid in sorted(hits))], "OK done"

    def _uid_store(self, uidset, op, flags):
        if getattr(self, "readonly", False):
            return [], "NO the mailbox is read-only"
        flags = set(flags.strip("()").split())
        for uid in expand(uidset):
            m = self._box()["messages"].get(uid)
            if m:
                m["flags"] = (m["flags"] | flags) if op.startswith("+") else (m["flags"] - flags)
        return [], "OK done"

    def _expunge(self, uidset=None):
        if getattr(self, "readonly", False):
            return [], "NO the mailbox is read-only"
        box = self._box()
        lines = []
        for uid in sorted(box["messages"]):
            if "\\Deleted" in box["messages"][uid]["flags"] and (uidset is None or uid in expand(uidset)):
                lines.append(f"* {self._seq(uid)} EXPUNGE")
                del box["messages"][uid]
        return lines, "OK done"

    def _uid_expunge(self, uidset):
        return self._expunge(uidset)

    def _transfer(self, uidset, dest, move):
        if getattr(self, "readonly", False):
            return [], "NO the mailbox is read-only"  # as Bridge answers UID COPY after EXAMINE
        if dest not in self.boxes:
            return [], "NO [TRYCREATE] no such mailbox"
        src, dst = self._box(), self.boxes[dest]
        order = expand(uidset)
        mapping, lines = {}, []
        for uid in order:
            m = src["messages"].get(uid)
            if not m:
                continue
            new = dst["next_uid"]
            dst["next_uid"] += 1
            dst["messages"][new] = {**m, "flags": set(m["flags"])}
            mapping[uid] = new
        src_uids = [uid for uid in order if uid in mapping]
        dst_uids = [mapping[uid] for uid in src_uids]
        if self.bridge_pairing:
            src_uids, dst_uids = sorted(src_uids), sorted(dst_uids)
        copyuid = f"[COPYUID {dst['uidvalidity']} {','.join(map(str, src_uids))} {','.join(map(str, dst_uids))}]"
        if move:
            if self.copyuid:
                lines.append(f"* OK {copyuid} moved")
            for uid in src_uids:
                lines.append(f"* {self._seq(uid)} EXPUNGE")
                del src["messages"][uid]
            return lines, "OK done"
        return lines, f"OK {copyuid} done" if self.copyuid else "OK done"

    def _uid_move(self, uidset, dest):
        return self._transfer(uidset, dest, True)

    def _uid_copy(self, uidset, dest):
        return self._transfer(uidset, dest, False)


def make_connection(cls, server, state="AUTH"):
    """An offline instance of `cls` wired to `server`, as after login."""
    conn = cls.__new__(cls)
    conn.debug = 0
    conn.state = state
    conn.literal = None
    conn.tagged_commands = {}
    conn.untagged_responses = {}
    conn.continuation_response = ""
    conn.is_readonly = False
    conn.tagnum = 0
    conn._tls_established = False
    # Set by IMAP4.__init__ in newer Pythons (3.14+); harmless in older ones.
    conn._readbuf = []
    conn._idle_responses = []
    conn._idle_capture = False
    conn._mode_ascii()
    conn.tagpre = b"T"
    conn.tagre = re.compile(br"(?P<tag>T\d+) (?P<type>[A-Z]+) (?P<data>.*)", re.ASCII)
    conn.capabilities = tuple(server.capabilities)
    conn.PROTOCOL_VERSION = "IMAP4REV1"
    conn.host, conn.port = "fake", 0
    conn._cmd_log_len, conn._cmd_log_idx, conn._cmd_log = 10, 0, {}
    server.close()
    conn.sock = server
    if not isinstance(getattr(type(conn), "file", None), property):
        conn.file = server   # older Pythons read through IMAP4.file
    return conn


def standard_server():
    """A server with the usual Proton mailboxes and three INBOX messages A, B, C."""
    server = FakeServer()
    for name in ("INBOX", "Archive", "Sent", "Drafts", "Spam", "Trash", "All Mail", "Starred",
                 "Folders/Work", "Folders/Work/Sub", "Labels/Todo"):
        server.add_box(name)
    for internal_id in ("A", "B", "C"):
        server.add_message("INBOX", internal_id)
    return server
