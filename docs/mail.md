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

1. **Snapshot**: `protonflow snapshot` copies the headers of every mailbox
   into the data folder (read-only: `EXAMINE` + `BODY.PEEK`).
2. **Report**: `protonflow report` summarizes senders, filing and labels.
3. **Taxonomy**: agree on the target folders and labels (see
   [best practices](mail-best-practices.md)). It is personal, so it lives in
   your profile folder, not in the repo.
4. **Rules**: express the taxonomy as rules in
   `<profile dir>/mail-rules.toml` (`protonflow init` creates an example).
   `protonflow rules test` shows what each rule would match.
5. **Plan**: `protonflow rules plan` or `protonflow rules refile` lists
   exactly which messages would be moved or labelled (read-only).
6. **Review, approve, apply**: only through the [write gate](write-gate.md).
   The account owner approves the exact plan by its hash; the apply step
   re-checks every message, journals each change and can undo it.
7. **Keep it sorted**: `protonflow rules sieve` generates one Proton Sieve
   filter from the same rules, so new mail is filed on arrival. Installing it
   is a write, so it goes through the same gate.
8. **Verify**: `protonflow probe --since <time the filter was saved>` checks
   where new mail actually landed; `protonflow expected` reports recurring
   documents that did not arrive; `protonflow overview` documents the result.

## Rollout order

One plan at a time. Each plan is built from a snapshot taken after the
previous one was applied and verified.

| # | step | changes | waits for |
|--:|---|---|---|
| 1 | Create the labels and folders the rules name (`rules plan --create-missing` writes `create.json`) | new, empty labels and folders | – |
| 2 | Install the generated filter for **new** mail; **disable** (don't delete) older hand-made filters | where new mail lands | 1 |
| 3 | Probe: let real mail arrive, then `protonflow probe` | nothing | 2 |
| 4 | Retro labels: `rules plan` gives mail already received its type labels, open mail also `Action` and the star | labels, stars | 3 |
| 5 | Re-file history, one `rules refile --source <mailbox>` plan per source; delete folders left empty | moves | 3 |
| 6 | Clean-up: delete the disabled filters, retire labels that only mirrored old folders (`labels clear --delete`) | deletions | 2 running 1–2 weeks; 5 |

Labels that carry no information at all, such as the ones an import from
another provider puts on every message, can be cleared at any point with
`protonflow labels clear --label <name> --delete`: it only removes labels and
needs no filter.

For a large mailbox, a throughput test first (move about 1,000 messages and
back, through the gate) shows how fast Bridge applies a plan.

Why this order:

- **Filters before moves.** Filters name folders by path. Renaming or
  emptying a folder an enabled filter still names misroutes new mail without
  any error. So: create the new folder, regenerate the filter, disable the old
  one, then move the mail and delete the empty folder.
- **Disable before delete.** Old filters stay disabled for one to two weeks;
  re-enabling one is the instant undo.
- **Labels last.** Until the history sits in its new folders, labels that
  mirror old folders are the only way to find it.
- A label cannot share its name with a **top-level** folder (the server
  refuses); nested folders may. Retire such a label before creating the folder.
