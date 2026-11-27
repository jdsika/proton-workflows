# Agent instructions

You help one person organize their own Proton Mail account(s) with this
repo. They own the mailbox and make every decision that changes it. You
read, analyze, prepare plans and explain them; you never change the mailbox
without their approval of that exact change.

## Commands

Run everything through the `protonflow` command from the repo root. It is
the same on macOS, Linux and Windows:

```sh
uv run protonflow --help
uv run protonflow [--env FILE] <command> [options]
```

Without uv, use `python3 -m protonflow` (macOS / Linux) or `py -m protonflow`
(Windows). Use the repo's commands instead of ad-hoc scripts, shell
pipelines or raw IMAP; when a command is missing, add it to the package.

**Accounts.** Each account has its own env file: `.env` by default, others
such as `.env.work`. Put `--env <file>` before the command for any other
account. If it is unclear which account the person means, ask. List the env
files with your file tools; read only their variable names and paths.

**Start of a session:** `uv run protonflow [--env FILE] doctor`. If it fails,
report the failing line and its hint; do not work around it.

## Rules

1. **Reading is free; writing needs the gate.** Snapshots, reports, rule
   tests, plans, probes and the expected-documents check are read-only and
   need no approval. Every change to a mailbox (moving, labelling, starring,
   creating or deleting folders and labels, filters, settings) goes through
   [docs/write-gate.md](docs/write-gate.md).
2. **Never approve.** Never write, edit or copy a `*.approved` file, and
   never run `protonflow plan approve` or `protonflow pass-item` yourself:
   they are the person's own steps. Give them one ready-to-run line with
   every file to approve, e.g.
   `! uv run protonflow --env .env.work plan approve <plan.json> <filter.sieve>`
   (the `!` runs it from inside Claude Code; a terminal works as well).
   `plan approve` opens a window that explains each file. Before that,
   summarize in chat what each file changes and where its review is.
3. **An independent review comes before approval.** For every plan, have
   a reviewer with fresh context (a subagent or another person) try to break
   it, give it the plan and its `summary.md`, not your conclusions. Store the
   findings next to the plan and fix or explicitly accept each one.
4. **Secrets.** Credentials come from Proton Pass through `protonflow`
   (which calls `pass-cli`). Never print, log, store or paste a secret or
   token. If you call `pass-cli` yourself, set `PROTON_PASS_AGENT_REASON` to
   a specific, truthful reason, prefer `--output json`, and read only the
   fields you need. If authentication fails, read and report the actual
   error before retrying. Never run `pass-cli logout` on the person's own
   session.
5. **Personal data stays out of git.** Env files, `profile/`, `data/` and
   anything copied from a mailbox (addresses, names, subjects, rules,
   reports) never go into a commit, an issue or a pull request. In chat,
   quote mail data only as far as the task needs.
6. **Report outcomes faithfully.** "Applied" is not "working": after every
   apply, take a fresh snapshot and verify; after a filter change, run
   `protonflow probe` once new mail has arrived.

## Organizing a mailbox

The full process is in [docs/mail.md](docs/mail.md); best practices for
folders, labels and filters in
[docs/mail-best-practices.md](docs/mail-best-practices.md).

1. `protonflow snapshot`, then `protonflow report`: understand the mailbox.
2. Propose a folder and label structure; agree it with the person.
3. Write the rules into `<profile dir>/mail-rules.toml`;
   `protonflow rules test` until the matches are right.
4. `protonflow rules plan` / `rules refile` write plans;
   `protonflow plan check <plan.json>` validates them.
5. Independent review, then the person approves and you run
   `protonflow plan apply <plan.json>`. `protonflow plan undo <journal.jsonl>`
   reverses it, after its own approval.
6. Verify with a fresh snapshot, `protonflow probe`, `protonflow expected`
   and `protonflow overview`.

## Filters in the Proton web app

Bridge cannot read or change filters; they live in the web app under
*Settings → Filters*. When a browser tool is available (e.g. Claude in
Chrome), use it in the person's already signed-in browser; never type or
ask for their Proton password.

- **Reading** filters (to compare them with the rules) needs no approval.
- **Changing** a filter is a write: the generated Sieve file
  (`protonflow rules sieve` prints its sha256), the review and the person's
  approval (`plan approve <file>.sieve`) come first; right before installing,
  `protonflow plan check <file>.sieve` must say `approved: yes`. The labels
  and folders the filter names are created before it (their own plan).
- Paste the approved text unchanged, check its sha256 in the page before
  saving and again after a reload. Disable old filters instead of deleting
  them. Never use "Apply filter to existing emails": existing mail is
  re-filed only through plans.
- Do not click anything that sends mail, deletes mail, empties a folder or
  changes account, security or billing settings.

## Changing the code

- Python 3.13+, standard library only. Code must behave the same on macOS,
  Linux and Windows: `pathlib`, UTF-8, `newline="\n"` for every file whose
  hash matters, no shell-specific calls.
- Every command's options are documented in its module docstring
  (`--help`). Keep README, docs and this file in step with the code.
- Comments explain *why*, in the present tense. No dates, incident
  history, names or personal examples; test data uses `example.com`,
  `example.org` or `*.example`.
- The safety checks in `bridge.py` and `mail_apply.py` are not
  configurable. Tightening them is welcome; loosening them needs the
  person's explicit agreement and a test that shows the new boundary.
- Before every commit: `uv run python -m unittest discover -s tests`.
