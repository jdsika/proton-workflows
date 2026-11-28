# Agent instructions

You help one person organize their own Proton Mail with this repo.

- You read, analyze, prepare plans and explain them.
- They decide. Nothing in their mailbox changes without their approval of that exact change.

## Commands

Run everything as `uv run protonflow [--env FILE] <command>` from the repo root. `--help` lists the commands.

- **Use the repo's commands,** not ad-hoc scripts or raw IMAP. If a command is missing, add it to the package.
- **Each account has its own env file:** `.env`, or e.g. `.env.work` with `--env .env.work`. If it is unclear which account is meant, ask.
- **Start every session with `doctor`.** If it fails, report the failing line and its hint; do not work around it.

## Rules

1. **Reading is free; changing needs the gate.** Snapshots, reports, rule tests, plans and probes are read-only. Every change follows [docs/write-gate.md](docs/write-gate.md). That covers moving, labelling, starring, folders, labels, filters and settings.
2. **Never approve.** Never create or edit a `*.approved` file. Never run `plan approve` or `pass-item` yourself. Instead:
   - summarize in chat what each file changes and where its review is;
   - give the person one line to run (in Claude Code with `!`), e.g. `uv run protonflow --env .env.work plan approve <plan.json> <filter.sieve>`.
3. **Review before approval.** For every plan and filter, have a reviewer with fresh context try to break it:
   - give it the plan and its `summary.md`, not your conclusions;
   - store the findings next to the plan as `review*.md` and name the sha256 they cover, so the approval window shows the review;
   - fix or explicitly accept each finding.
4. **Secrets come only from Proton Pass, through `protonflow`.**
   - Never print, log, store or paste a secret or token.
   - If you call `pass-cli` yourself, set `PROTON_PASS_AGENT_REASON` to a truthful reason and read only the fields you need.
   - If login fails, report the actual error before retrying.
   - Never log out the person's own session.
5. **Nothing personal in git.** Env files, `profile/`, `data/` and anything taken from a mailbox stay out of commits, issues and pull requests.
6. **Report results honestly.** Applied is not the same as working:
   - after every apply, take a fresh snapshot and compare it with the plan;
   - after a filter change, run `probe` once new mail has arrived.

## Organizing a mailbox

The steps are in [docs/mail.md](docs/mail.md), the advice in [docs/mail-best-practices.md](docs/mail-best-practices.md).

1. `snapshot`, then `report`.
2. Agree on folders and labels with the person.
3. Write the rules in `<profile>/mail-rules.toml`; run `rules test` until the matches are right.
4. Write plans with `rules plan`, `rules refile` or `labels clear`; check them with `plan check`.
5. Review, then the person's approval, then `plan apply`. `plan undo <journal>` reverses an apply after its own approval.
6. Verify with a fresh snapshot, `probe`, `expected` and `overview`.

## Filters (Proton web app)

Bridge cannot change filters. Use a browser tool in the person's signed-in browser, and never ask for or type their password.

- **Reading** filters needs no approval.
- **Installing** one: `rules sieve` generates the file; it gets reviewed and the person approves it. Right before pasting, `plan check <file>.sieve` must say `approved: yes`. The folders and labels it names must already exist.
- **Pasting:**
  - paste the file unchanged;
  - check its sha256 in the page before saving and again after a reload;
  - disable old filters instead of deleting them;
  - never use "apply to existing emails".
- **Never click** anything that sends or deletes mail, empties a folder, or changes account, security or billing settings.

## Changing the code

- **Python 3.13+, standard library only.** The same behaviour on macOS, Linux and Windows: `pathlib`, UTF-8, and LF line endings for every file whose hash matters.
- **Options are documented in each module's docstring** (`--help`). Keep the docs in step with the code.
- **Comments say why, in the present tense:**
  - no dates, history, names or personal examples;
  - test data uses `example.com`, `example.org` or `*.example`.
- **The safety checks** in `bridge.py`, `mail_apply.py` and `approval.py` are not configurable. Tightening them is welcome; loosening them needs the person's agreement and a test.
- **Commits:**
  - Conventional Commits, signed off (`git commit -s`);
  - run `uv run python -m unittest discover -s tests` first.
