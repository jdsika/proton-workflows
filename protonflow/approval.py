"""The account owner's approval of plans, undo journals and filters.

`protonflow plan approve FILE [FILE ...]` explains each file in plain words
(what changes, what an undo cannot restore, which review covers this exact
sha256) and asks the owner to approve it: in a window on the desktop, or, if
there is none (or with --terminal), in the terminal by retyping the start of
the sha256. Approving writes `<file>.approved` holding the sha256 of the
exact bytes that were shown; `apply` and `undo` refuse anything else, and
`plan check` reports whether a filter file is approved before it is pasted.

A filter is approved only if it is exactly what the current rules generate,
and it is explained from those rules, not from the file's own comments.

The window and the terminal prompt wait for a person; nothing in the code can
tell who clicks. That an agent never approves is a rule in AGENTS.md.
"""
import collections
import datetime as dt
import hashlib
import os
import pathlib
import subprocess
import sys

from . import bridge, config

PROTECTED = bridge.PROTECTED_MAILBOXES


def _short(mailbox):
    return mailbox.removeprefix("Folders/") if mailbox else "its folder (searched at undo time)"


def _counts(counter):
    return ", ".join(f"{_short(k)} {n:,}" for k, n in counter.most_common())


def explain(actions):
    """Plain-language lines for a list of plan actions."""
    lines = []
    created = collections.defaultdict(list)
    deleted = collections.defaultdict(list)
    moves = collections.Counter()
    added = collections.defaultdict(collections.Counter)
    removed = collections.defaultdict(collections.Counter)
    flags = collections.Counter()
    for a in actions:
        typ, msgs = a["type"], a.get("messages") or []
        if typ in ("create_folder", "create_label"):
            created[typ].append(a.get("path") or a.get("name"))
        elif typ in ("delete_empty_folder", "delete_empty_label"):
            deleted[typ].append(a.get("path") or a.get("name"))
        elif typ == "rename_folder":
            lines.append(f"Rename the folder {a['path']} to {a['new_path']}.")
        elif typ == "reparent_folder":
            lines.append(f"Move the folder {a['path']} to {a['new_path']}.")
        elif typ == "move_messages":
            moves[(a["from_mailbox"], a["to_mailbox"])] += len(msgs)
        elif typ == "add_label":
            added[a["label"]][a.get("mailbox")] += len(msgs)
        elif typ == "remove_label":
            for m in msgs:
                removed[a["label"]][m.get("folder") or "unknown folder"] += 1
        elif typ == "flag":
            flags[(a["flag"], a["set"], a["mailbox"])] += len(msgs)
    if created["create_folder"]:
        lines.append("Create the folders " + ", ".join(created["create_folder"]) + ".")
    if created["create_label"]:
        lines.append("Create the labels " + ", ".join(created["create_label"]) + ".")
    for (src, dst), n in sorted(moves.items(), key=lambda kv: -kv[1]):
        lines.append(f"Move {n:,} messages from {_short(src)} to {_short(dst)}.")
    for label, where in added.items():
        lines.append(f"Add the label {label} to {sum(where.values()):,} messages ({_counts(where)}).")
    for label, where in removed.items():
        lines.append(f"Remove the label {label} from {sum(where.values()):,} messages ({_counts(where)}); "
                     "the messages stay in their folders.")
    for (flag, value, mailbox), n in flags.items():
        what = {("\\Flagged", True): "Star", ("\\Flagged", False): "Remove the star from",
                ("\\Seen", True): "Mark as read", ("\\Seen", False): "Mark as unread"}[(flag, value)]
        lines.append(f"{what} {n:,} messages in {_short(mailbox)}.")
    if deleted["delete_empty_label"]:
        lines.append("Then delete the labels " + ", ".join(deleted["delete_empty_label"]) + " (only if empty).")
    if deleted["delete_empty_folder"]:
        lines.append("Then delete the folders " + ", ".join(deleted["delete_empty_folder"]) + " (only if empty).")
    return lines


def undo_limits(actions):
    """What `plan undo` could not restore after these actions."""
    limits = []
    protected = collections.defaultdict(collections.Counter)
    for a in actions:
        if a["type"] == "remove_label":
            for m in a.get("messages") or []:
                if m.get("folder") in PROTECTED:
                    protected[a["label"]][m["folder"]] += 1
    for label, where in protected.items():
        limits.append(f"An undo cannot put the label {label} back on {sum(where.values()):,} messages in "
                      f"{', '.join(where)}: Sent, Drafts, Spam and Trash are never changed.")
    if any(a["type"].startswith("delete_empty") for a in actions):
        limits.append("Deleted labels and folders come back empty and without their colour.")
    return limits


def find_reviews(path, digest):
    """Review files that name this sha256 (at least its first 8 characters)."""
    roots = {p.resolve() for p in (path.parent, path.parent.parent, config.DATA_DIR / "plans")}
    found = set()
    for root in roots:
        if not root.is_dir():
            continue
        for review in root.rglob("review*.md"):
            try:
                if digest[:8] in review.read_text(encoding="utf-8", errors="replace"):
                    found.add(review.resolve())
            except OSError:
                pass
    return sorted(found)


class Item:
    """One file to approve, with everything the owner should see."""

    def __init__(self, path):
        from . import mail_apply   # imported here: mail_apply imports this module
        self.path = pathlib.Path(path)
        raw = self.path.read_bytes()
        self.digest = hashlib.sha256(raw).hexdigest()
        self.problems, self.lines, self.limits, self.summary = [], [], [], None
        if self.path.suffix == ".sieve":
            # Explained from the rules, never from the file's own comments:
            # the file must be exactly what the current rules generate.
            from . import mail_rules
            rules_file = mail_rules.rules_path()
            self.kind, self.title = "filter", f"Filter for new mail: {self.path.name}"
            try:
                source = rules_file.read_bytes()
                rules, _ = mail_rules.load_rules(rules_file)
                expected = mail_rules.to_sieve(rules, hashlib.sha256(source).hexdigest()).encode("utf-8")
            except (OSError, ValueError) as exc:
                rules, expected = [], None
                self.problems.append(f"cannot read the rules {rules_file}: {exc}")
            if expected is not None and raw != expected:
                self.problems.append(f"not the filter the current rules ({rules_file}) generate: regenerate it "
                                     "with `protonflow rules sieve` and approve that file")
            self.title += f" ({len(rules)} rules)"
            self.lines = ["Replace the generated Proton filter with this text. It files only mail that arrives "
                          "from now on; existing mail is not touched. Spam, blocked senders and your own "
                          "mail are skipped.", "Rules, first match wins:",
                          *(f"  {i}. {mail_rules.describe(rule)}" for i, rule in enumerate(rules, 1))]
            self.limits = ["Going back means pasting the previous filter text again (kept in the data folder)."]
        elif self.path.suffix == ".jsonl":
            self.kind, self.title = "undo", f"Undo of {self.path.name}"
            try:
                header, records, digest = mail_apply.read_journal(self.path)
                actions = mail_apply.inverse_actions(records)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                header, actions = None, []
                self.problems.append(f"not a readable protonflow journal ({type(exc).__name__}: {exc})")
            if header is not None:
                if digest != self.digest:
                    self.problems.append("the journal changed while it was read")
                self.problems += mail_apply.Checker(located=True).check_plan(
                    {"plan_id": header["plan_id"], "created": "", "snapshot": "", "actions": actions})
                self.title = f"Undo of plan {header['plan_id']} ({self.path.name})"
            self.lines = explain(actions)
            self.limits = ["Messages that were moved or deleted since are skipped, with the reason in the "
                           "journal."]
        else:
            plan, problems, _, digest = mail_apply.load_plan(self.path)
            if digest != self.digest:
                self.problems.append("the plan changed while it was read")
            self.problems += problems
            actions = plan.get("actions") or [] if isinstance(plan, dict) else []
            self.kind = "plan"
            self.title = f"Plan {plan.get('plan_id') if isinstance(plan, dict) else '?'} ({self.path.name})"
            if not problems:
                self.lines = explain(actions)
                self.limits = undo_limits(actions)
            # summary.md describes plan.json; other plans in the folder (create.json) have none.
            summary = self.path.with_name("summary.md")
            self.summary = summary if self.path.name == "plan.json" and summary.is_file() else None
        self.reviews = find_reviews(self.path, self.digest)

    @property
    def approvable(self):
        return not self.problems

    def text(self):
        """The full explanation, as shown in the window and the terminal."""
        out = [self.title, "=" * min(len(self.title), 100), *self.lines]
        if self.limits:
            out += ["", "Cannot be undone:" if self.kind == "plan" else "Note:", *(f"  - {x}" for x in self.limits)]
        out.append("")
        if self.reviews:
            out.append("Review: this sha256 is named in " + ", ".join(_rel(r) for r in self.reviews))
        else:
            out.append("Review: NO review file mentions this sha256. Have it reviewed before approving.")
        if self.problems:
            out += ["", "CANNOT BE APPROVED:", *(f"  - {p}" for p in self.problems)]
        out += [f"sha256: {self.digest}", f"file: {self.path}"]
        if self.summary:
            out.append(f"details: {self.summary}")
        return "\n".join(out)

    def approve(self, note=""):
        """Write the approval file, if the file still has the bytes that were shown."""
        if hashlib.sha256(self.path.read_bytes()).hexdigest() != self.digest:
            raise PermissionError(f"{self.path.name} changed after it was shown; nothing approved")
        approval = self.path.with_name(self.path.name + ".approved")
        # The UTC time lets apply tell an approval given after an undo from an older one.
        stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        approval.write_text(f"{self.digest}  approved {stamp} {note}".rstrip() + "\n",
                            encoding="utf-8", newline="\n")
        return approval


def _rel(path):
    return config.repo_relative(path)


def open_file(path):
    """Open a file with the desktop's default application."""
    try:
        if sys.platform == "win32":
            os.startfile(path)  # noqa: S606 - a local file the owner asked to see
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])
    except OSError as exc:
        print(f"cannot open {path} ({exc}); open it yourself")


def approve_terminal(items, ask=input):
    """Ask for each approvable item: retype the first 8 characters of its sha256."""
    approved = []
    try:
        for item in items:
            print("\n" + item.text() + "\n")
            if not item.approvable:
                print("not approvable")
                continue
            if ask("Type the first 8 characters of the sha256 to approve (Enter skips): ").strip().lower() \
                    != item.digest[:8]:
                print("not approved")
                continue
            note = ask("Note, e.g. who approved after which review (optional): ").strip()
            approved += _approve([item], note)
    except EOFError:
        raise PermissionError("approve got no keyboard input: use the window, or run it in a terminal") from None
    return approved


def approve_window(items):
    """Show the items in a desktop window; return the approval files written.

    Raises RuntimeError when no window can be shown (no tkinter, no display).
    """
    try:
        import tkinter as tk
        from tkinter import scrolledtext
        root = tk.Tk()
    except Exception as exc:
        raise RuntimeError(f"no window available ({exc})") from None
    root.title(f"protonflow: approve changes ({config.ENV_FILE.name})")
    # TkFixedFont is Tk's portable name for the platform's monospace font.
    text = scrolledtext.ScrolledText(root, width=110, height=32, wrap="word", font="TkFixedFont")
    text.insert("1.0", f"Account settings: {config.ENV_FILE}\n\n" + "\n\n\n".join(i.text() for i in items))
    text.configure(state="disabled")
    text.pack(fill="both", expand=True, padx=8, pady=8)
    checks = []
    for item in items:
        row = tk.Frame(root)
        row.pack(fill="x", padx=8)
        var = tk.BooleanVar(value=False)
        tk.Checkbutton(row, text=f"Approve: {item.title}  [{item.digest[:8]}]", variable=var,
                       state="normal" if item.approvable else "disabled").pack(side="left")
        if item.summary:
            tk.Button(row, text="Open details", command=lambda p=item.summary: open_file(p)).pack(side="right")
        tk.Button(row, text="Open file", command=lambda p=item.path: open_file(p)).pack(side="right")
        checks.append((item, var))
    bottom = tk.Frame(root)
    bottom.pack(fill="x", padx=8, pady=8)
    tk.Label(bottom, text="Note (optional):").pack(side="left")
    note = tk.Entry(bottom, width=50)
    note.pack(side="left", padx=4)
    result, note_text = [], [""]

    def approve():
        result.extend(item for item, var in checks if var.get())
        note_text[0] = note.get().strip()
        root.destroy()

    tk.Button(bottom, text="Cancel", command=root.destroy).pack(side="right")
    tk.Button(bottom, text="Approve checked", command=approve).pack(side="right", padx=4)
    # Started from a terminal, the window may open behind it (macOS, some
    # Linux window managers): raise it once, then let it behave normally.
    root.lift()
    root.attributes("-topmost", True)
    root.after(800, lambda: root.attributes("-topmost", False))
    root.mainloop()
    return _approve(result, note_text[0])


def _approve(items, note):
    """Write the approvals one by one; a file that changed is reported, the others still count."""
    written = []
    for item in items:
        try:
            written.append(item.approve(note))
        except PermissionError as exc:
            print(f"not approved: {exc}")
    return written


def run(paths, terminal=False, ask=input, interactive=None):
    """Explain and approve; return an exit code."""
    items = []
    for p in paths:
        try:
            items.append(Item(p))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"cannot read {p}: {exc}")
    if not items:
        return 1
    approved = None
    if not terminal:
        try:
            approved = approve_window(items)
        except RuntimeError as exc:
            print(f"{exc}; asking in the terminal instead")
    if approved is None:
        if not (sys.stdin.isatty() if interactive is None else interactive):
            raise PermissionError("approve needs the account owner: a desktop window or an interactive terminal")
        approved = approve_terminal(items, ask=ask)
    for approval in approved:
        print(f"approved: {approval}")
    if len(approved) < len(paths):
        print(f"not approved: {len(paths) - len(approved)} of {len(paths)}")
    return 0 if len(approved) == len(paths) else 1
