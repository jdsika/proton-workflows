# Mail: structure and labels

## Proton's model, as seen through Bridge

- A message lives in **exactly one folder**: `INBOX`, `Archive`, `Sent`,
  `Drafts`, `Spam`, `Trash` or a custom `Folders/...` folder. Moving a message
  between them is an IMAP `MOVE`.
- A message can carry **any number of labels**. Each label is a mailbox under
  `Labels/...`; copying a message there adds the label, expunging it from
  there removes only the label.
- `All Mail` and `Starred` are views, not storage.

So folders answer *"where does this live?"* (one answer) and labels answer
*"what is this about / what do I need to do?"* (several answers).

## Process

1. **Snapshot** – `python -m protonflow.mail_snapshot` copies headers of every
   mailbox into the data folder (read-only: `EXAMINE` + `BODY.PEEK`).
2. **Report** – `python -m protonflow.mail_report` summarizes senders, filing
   and labels into the data folder.
3. **Taxonomy** – agree on the target folder and label structure. It is
   personal, so it lives in your profile folder (`PROTONFLOW_PROFILE_DIR`),
   not in the repo.
4. **Rules** – express the taxonomy as sender/list rules, also in the profile
   folder.
5. **Plan** – a dry run lists exactly which messages each rule would move or
   label (read-only).
6. **Review, approve, apply** – only through the [write gate](write-gate.md):
   the account owner approves the exact plan by hash, the apply step re-checks every
   message, journals each change and can undo it.
7. **Keep it sorted** – generate Proton Sieve filters from the same rules so
   new mail is filed on arrival. Installing filters is a write, so it goes
   through the same gate.

## Rollout order

One plan at a time; each plan is built from a snapshot taken after the
previous one was applied (and verified, where real mail can verify it).

| # | plan | changes | waits for |
|--:|---|---|---|
| 1 | Filter for **new** mail: type labels, `Action` and star for important senders | new mail only | – |
| 2 | Retro labels and filter revision: `python -m protonflow.mail_rules plan` gives mail already received its type labels; open mail (recent, still in INBOX or unread, DMARC pass) also `Action` and the star; with `--surface`, open unread mail an old filter filed away goes back to INBOX. The regenerated filter is installed right after. | labels, stars, a few moves to INBOX, new mail | fresh snapshot |
| 3 | Throughput test: move ~1,000 messages and back | nothing lasting | fresh snapshot |
| 4 | Filter switch-over: create the new folders, regenerate the filter, **disable** the old filters | where new mail lands | 1 verified by real mail |
| 5 | Re-file history, one plan per source folder; delete folders left empty | moves | 3, 4 |
| 6 | Clean-up: delete the old filters, retire mirror labels | deletions | 4 running 1–2 weeks; 5 |
| 7 | Expected-documents report | nothing (read-only) | 5 |

Why this order:

- **Filters before moves.** Filters name folders by path. Renaming or
  emptying a folder an enabled filter still names misroutes new mail without
  any error. So: create the new folder, regenerate the filter, disable the old
  one, then move the mail and delete the empty folder.
- **Disable before delete.** Old filters stay disabled for one to two weeks;
  re-enabling one is the instant undo.
- **Labels last.** Until the history sits in its new folders, the mirror
  labels are the only way to find it.
- A label cannot share its name with a **top-level** folder (the server
  refuses); nested folders may. Retire such a label before creating the folder.
