# Write gate

Reading for analysis is always allowed. **Every write to a live system must be
reviewed and explicitly approved before it runs.** This applies to Mail
(moves, labels, flags, folders, filters), Drive, Calendar and Pass alike.

## Steps

1. **Plan (read-only).** A dry run (e.g. `protonflow rules plan` or
   `protonflow rules refile`) writes a plan file to `<data dir>/plans/`.
   It lists every single action: which message, from where, to where, and
   which rule caused it. It never contacts the server in write mode.
2. **Review.** A human-readable summary of the plan goes into the PR or chat:
   counts per rule, per source and per target, plus samples. Edge cases
   (personal mail, unread mail, mail from the last 30 days) are called out.
3. **Adversarial review.** An independent reviewer with fresh context (a
   separate agent or another person, not the plan's author) tries to break
   the plan: wrong matches, syntax the server rejects, conflicts with
   existing filters, spam or phishing that could be promoted, irreversible
   side effects. Each finding is fixed (which produces a new plan and a new
   review) or explicitly accepted. The review is stored next to the plan as
   `review*.md` and names the sha256 it covers (at least its first 8
   characters); that is how the approval window finds it.
4. **Approve.** The account owner explicitly approves *that* plan,
   identified by its SHA-256, after reading the review. Approval never
   carries over to a different or regenerated plan. The owner runs (in a
   terminal, or with `!` from inside an agent session such as Claude Code):

   ```
   protonflow plan approve <file> [<file> ...]    plans, undo journals, filters (.sieve)
   ```

   A window opens on the owner's desktop (tkinter, part of Python on
   macOS, Linux and Windows). For each file it shows in plain words what
   will change, what an undo could not restore, and which review file names
   this exact sha256, or a warning that none does. Buttons open the file and
   its `summary.md`. The owner ticks what they approve and clicks *Approve
   checked*. Without a desktop (SSH, a server, a Python without Tk), or with
   `--terminal`, the same explanation is printed and the owner retypes the
   first 8 hex digits of each sha256 instead.

   The window and the prompt wait for a person, but the code cannot tell who
   clicks: that agents never run `plan approve` is a rule in AGENTS.md. The
   approval binds the bytes that were shown: a file that changed after it was
   shown is not approved. It writes `<file>.approved` next to the file: the
   sha256 first, then `approved`, the UTC time and a free-text note.
   `protonflow plan check <file>` prints the sha256 and whether it is
   approved.

   - A **filter** is approvable only if it is exactly what the current rules
     generate; editing the rules afterwards makes `plan check` refuse it.
   - An **undo** ends what the approval allowed: applying the same plan again
     needs an approval given after the undo.
   - Plans, snapshots and journals belong to the account whose data folder
     holds them (`plans/`, `snapshots/`, `journal/`); apply and undo refuse
     another account's files, so the right `--env` must be given.
5. **Apply.** `protonflow plan apply <plan.json>` reads the plan
   file once, hashes exactly those bytes, runs the offline check on them and
   then asks `bridge.connect(reason, approved_plan=<plan>, digest=…)` for a
   writable connection. That call refuses unless the digest equals the hash
   in `<plan>.approved`; nothing is connected or fetched from Pass before
   that. Before each message action it re-checks that the mailbox's
   UIDVALIDITY is unchanged and fetches `X-Pm-Internal-Id` (or, for messages
   without one, Message-ID) at the planned UID; mismatches are skipped and
   reported, never guessed. `add_label` also skips messages that already
   carry the label, so an undo never removes a label the owner had set
   before. It works in batches of at most 150 UIDs, stops at the first
   server error and journals every completed step and every skip, only after
   the server confirmed it, as one JSON line in
   `<data dir>/journal/<plan_id>-<timestamp>.jsonl`. The line holds what is needed
   to reverse the step (destination UIDs from `COPYUID`, internal ids, the
   previous flag state). The summary never prints message contents. Plans
   must be built from a snapshot taken with the current snapshot tool: older
   snapshots have no `internal_id`/`uidvalidity` and `check` refuses such
   plans.
6. **Undo.** `protonflow plan undo <journal.jsonl>` builds the
   inverse of every completed step, in reverse order, and runs it through the
   same apply machinery: moved messages are moved back, added labels removed,
   removed labels re-added (the message is looked up in whatever folder it is
   in by then; one in Sent, Trash, Spam or Drafts is skipped, with the reason
   in the journal, because those are never touched), flags reverted, created folders and labels
   deleted only if empty, renames reversed, deleted folders re-created
   (empty). Messages are found through their recorded destination UID when
   it still verifies, otherwise by one batched `UID SEARCH OR HEADER
   X-Pm-Internal-Id …` per 150 ids followed by a fetch that compares the ids
   exactly. Message-ID is searched only for messages that have no internal
   id, and only a unique match counts; a refused search is a skip. An undo
   is a write, so it needs `<journal>.approved` with the journal's sha256
   (`protonflow plan approve <journal.jsonl>`) and writes a journal of its own, which can be
   undone again the same way. A journal that stopped mid-way can be undone:
   only the steps it recorded as done are reversed.
7. **Probe.** Applied is not the same as working. After every apply, a fresh
   snapshot is compared with the plan (every label, star and move), and once
   real mail arrives, `protonflow probe --since <save time>`
   compares where each new message landed with what the rules intend. It
   lists failures, changes you may have made yourself, and new mail no rule
   matched. The probe shares the rules' model, so it finds where the filter
   (or an older one) deviates from the rules. Whether the rules capture the
   intent is judged from the unmatched list and from the mail itself.
8. **Filters** are installed in the web app (Bridge cannot manage them): the
   labels and folders a filter names are created first (their own plan), the
   filter file is approved like a plan (`<file>.sieve.approved`, verified
   with `protonflow plan check <file>.sieve` right before installing), the
   approved text is pasted, its hash is checked in the page before Save and
   again after a reload, and "Apply filter to existing emails" is never used.
   Rollback restores the previous filter text before any undo deletes the
   labels or folders it names.

## Hard limits

These are built into the writable connection (`bridge.GatedIMAP4`) and are
not configurable:

- Every write verb must match a fixed argument grammar (`MOVE`/`COPY`: one
  UID set and one well-formed mailbox name; `STORE`: UID set,
  `+FLAGS` or `-FLAGS` (never a bare `FLAGS`, which would replace all flags),
  and a parenthesised list of `\Seen`, `\Flagged` or `\Deleted` only;
  `RENAME`: two mailbox names, both checked; and so on). A UID set names
  explicit UIDs only: no `*`, no 0, at most 1,000 UIDs per command. Anything
  else is refused before it reaches the socket: several arguments packed into
  one, an empty or quoted-empty argument, a mailbox name with a quote or
  backslash, any staged literal, `APPEND`, and write verbs the tools do not
  use (`SUBSCRIBE`, ACLs, quotas, metadata). Newer Python patch releases
  quote and check some arguments inside `imaplib` itself; the guard does not
  rely on that.
- No `DELETE` or `RENAME` of or onto `INBOX` or another system mailbox.
  Protected names are compared case-insensitively and without a trailing
  `/`, so no server-side normalisation can reach them.
- `EXPUNGE` and `STORE \Deleted` only inside `Labels/*`, where an expunge
  merely removes the label, and only as `UID EXPUNGE` of named UIDs (the
  server must advertise UIDPLUS; a plain `EXPUNGE` or a `CLOSE` would also
  remove other clients' `\Deleted` messages). `CLOSE` is refused everywhere
  and the `close()` method always raises; the tools use `unselect()`. There is no permanent
  deletion of mail; emptying Trash or expunging a folder would need its
  own tool and its own explicit approval.
- No `MOVE` or `COPY` whose destination or selected source is
  `Trash`, `Spam`, `Drafts`, `Sent` or `All Mail`.
- No `MOVE`, `COPY`, `STORE`, `EXPUNGE` or `CLOSE` unless the server
  confirmed a `SELECT`/`EXAMINE` with a tagged OK: after a failed select
  the selection is unknown (some servers keep the previous mailbox) and
  writes are refused until the next successful select.
- The plan check additionally refuses folders deeper than three levels,
  moves into labels or virtual mailboxes, flags other than `\Flagged` and
  `\Seen`, and deleting folders that still have children.
- Every connection, read-only or gated, checks the verb of every command at
  imaplib's lowest level (`_command`), including `xatom()` and `UID` sub-verbs,
  and refuses raw `send()`, staged literals and arguments containing line
  breaks. Read-only code paths use `bridge.connect(reason)`; only
  `mail_apply` passes `approved_plan=`.
