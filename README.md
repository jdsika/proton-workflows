# proton-workflows

Tools for organizing and automating how we use the Proton suite — Mail,
Calendar, Drive and Pass — and how they work together. The repo is shared:
it contains only generic code and docs, and each person runs it against their
own Proton account with their own settings.

## Principles

- **No personal data in git.** Everything person-specific lives outside the
  repo: settings in `.env`, taxonomy and sorting rules in your profile folder,
  secrets in your Proton Pass. Snapshots, reports, plans and journals go to the
  data folder. All of these are git-ignored.
- **Secrets come from Proton Pass at runtime** via `pass-cli`. Nothing secret
  is ever written to disk, logs or stdout.
- **Read freely, write only through a reviewed gate.** Reading for analysis is
  always fine. Connections are read-only by default: `bridge.connect()` refuses
  every IMAP command that changes state. Any write (moving or labeling mail,
  creating folders, filters, Drive or Calendar changes) goes through the
  [write gate](docs/write-gate.md): plan → adversarial review by an
  independent reviewer → explicit human approval of that exact plan →
  journaled apply → undo available.

## Setup (per person)

1. Install [Proton Mail Bridge](https://proton.me/mail/bridge), sign in, and
   keep it running.
2. Install [pass-cli](https://protonpass.github.io/pass-cli/) and log in with
   `pass-cli login`.
3. In Proton Pass, create a **custom item** with a section `IMAP` holding the
   fields `Hostname`, `Port`, `Username`, `Password` (hidden) and `Security`,
   copied from Bridge's mailbox details. Add an `SMTP` section the same way.
4. Copy `.env.example` to `.env` and fill in your vault and item names.
5. Install Python 3.13 (stdlib only, nothing else to install) and check:

   ```powershell
   python -m unittest discover -s tests   # offline, touches nothing
   python -m protonflow.mail_inventory    # read-only, needs Bridge and Pass
   ```

## How the pieces connect

| Service  | Access path                                         | Status     |
|----------|-----------------------------------------------------|------------|
| Mail     | Proton Mail Bridge, IMAP/SMTP on localhost          | in use     |
| Pass     | `pass-cli` (directly or through a wrapper script)   | in use     |
| Drive    | Local Proton Drive sync folder (`.env`)             | to explore |
| Calendar | No Bridge/CalDAV access; options to investigate     | to explore |

Bridge exposes Proton's model over IMAP like this: every message sits in
exactly **one folder** (`INBOX`, `Archive`, `Sent`, `Folders/...`, …) and can
carry any number of **labels**, which appear as mailboxes under `Labels/...`.
`All Mail` and `Starred` are virtual views.

## Layout

```
protonflow/          Python package (stdlib only)
  config.py          per-person settings from .env
  creds.py           credential lookup via Proton Pass
  bridge.py          guarded IMAP connection to Bridge: read-only, or gated by an approved plan
  mail_inventory.py  folders/labels with message counts (read-only)
  mail_snapshot.py   header snapshot of all mailboxes (read-only)
  mail_report.py     how mail is filed and labeled today
  mail_rules.py      sorting rules: dry run against a snapshot, compile to Sieve
  mail_apply.py      check / apply / undo a plan through the write gate (journaled)
  mail_probe.py      does the installed filter do what the rules intend? (read-only)
  mail_expected.py   did every recurring statement, bill and certificate arrive? (read-only)
tests/               unit tests against an in-memory IMAP server (no Bridge needed)
docs/                design notes and decisions
  mail-best-practices.md  how to structure Proton Mail (folders, labels, filters)
  mail.md                 mail reorganization process
  write-gate.md           how every write is reviewed, approved, applied and undone
.env.example         template for your personal .env
```

## Roadmap

1. **Mail structure and labels.** Analyze the current mailbox, agree on a
   folder/label taxonomy, re-file existing mail, and clean up empty or
   duplicate folders.
2. **Automatic sorting.** Generate Proton Sieve filters from the same rules
   so new mail lands in the right place.
3. **Mail ↔ Drive.** File important attachments (invoices, contracts,
   tickets) into a matching Drive structure.
4. **Mail ↔ Calendar.** Bookings, invitations and deadlines into Calendar.
