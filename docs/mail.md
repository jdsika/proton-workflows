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
