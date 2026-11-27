# proton-workflows

Tools to organize and automate Proton Mail: snapshot and analyze a mailbox,
define sorting rules once, compile them to a Proton Sieve filter, and re-file
existing mail through a reviewed, journaled, undoable write gate.

The repo is shared and contains only generic code and docs. Each person runs
it against their own Proton account(s) with their own settings, which never
enter git.

## Principles

- **No personal data in git.** Settings live in `.env` files, rules and notes
  in your profile folder, snapshots, reports, plans and journals in your data
  folder. All of these are git-ignored.
- **Secrets come from Proton Pass at runtime** through `pass-cli`. Nothing
  secret is written to disk, logs or output.
- **Read freely, write only through the gate.** Connections are read-only by
  default and refuse every IMAP command that changes state. Every change goes
  through the [write gate](docs/write-gate.md): plan → independent review →
  the account owner approves that exact plan → journaled apply → undo.

## Requirements

| What | Why | Install |
|---|---|---|
| [Proton Mail Bridge](https://proton.me/mail/bridge) | IMAP access to your mailbox on localhost | Sign in and keep it running |
| [pass-cli](https://protonpass.github.io/pass-cli/get-started/installation/) | Reads the Bridge password from Proton Pass | `pass-cli login` once |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Runs the tools with the right Python on every OS | See below |

Install uv:

- macOS / Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`
  (or `brew install uv`)
- Windows: `winget install --id=astral-sh.uv -e`

uv downloads Python 3.13 by itself if needed. The tools use the Python
standard library only. Without uv, any Python 3.13+ works: replace
`uv run protonflow` with `python3 -m protonflow` (macOS / Linux) or
`py -m protonflow` (Windows).

## Setup

All commands are identical on macOS, Linux and Windows. Run them in the
repo folder.

```sh
git clone https://github.com/jdsika/proton-workflows.git
cd proton-workflows
uv run protonflow init        # creates .env, profile/ and data/
```

1. Edit `.env`: the Proton Pass vault and the title for your Bridge item.
2. Store your Bridge settings in Proton Pass. In Bridge, open
   *Settings → your account → Mailbox details*, then run

   ```sh
   uv run protonflow pass-item
   ```

   in your own terminal window (it needs the keyboard, so not through an
   agent's shell) and copy the values when asked. It creates a custom item with the sections
   `IMAP` and `SMTP`. The password is Bridge's mailbox password, not your
   Proton password.
3. Check the whole chain (read-only):

   ```sh
   uv run protonflow doctor
   ```

### More than one account

Bridge can serve several accounts. Give each account its own env file:

```sh
uv run protonflow --env .env.work init
uv run protonflow --env .env.work pass-item
uv run protonflow --env .env.work doctor
```

`init` gives the new account its own Pass item title and its own
`profile/work` and `data/work` folders. Put `--env <file>` before the
command whenever you work with that account.

## Commands

```sh
uv run protonflow --help                 # all commands
uv run protonflow <command> --help       # options of one command
```

| Command | Does | Writes to the mailbox? |
|---|---|---|
| `init` | Creates the env file, profile and data folders | no |
| `pass-item` | Stores the Bridge settings in Proton Pass (you type the password) | no |
| `doctor` | Checks Python, pass-cli, the Pass item and the Bridge connection | no |
| `inventory` | Folders and labels with message counts | no |
| `snapshot` | Saves the headers of every mailbox to the data folder | no |
| `report` | How mail is filed and labeled today | no |
| `rules test` | What each rule would match | no |
| `rules sieve` | Generates the Sieve filter from the rules | no |
| `rules plan` / `rules refile` | Writes a plan: labels, stars, moves | no (plan only) |
| `labels clear` | Writes a plan that takes labels off all their messages | no (plan only) |
| `plan check` | Validates a plan (or a filter) offline, prints its sha256 and whether it is approved | no |
| `plan approve` | The account owner approves plans, undo journals and filters in a window that explains each | no |
| `plan apply` | Applies an approved plan, journaled | **yes** |
| `plan undo` | Reverses an applied journal (needs its own approval) | **yes** |
| `probe` | Does the installed filter do what the rules intend? | no |
| `expected` | Did every recurring statement, bill or certificate arrive? | no |
| `overview` | Rules, folder tree and labels with counts | no |

The typical first session with a mailbox:

```sh
uv run protonflow snapshot
uv run protonflow report
# write your rules in profile/mail-rules.toml, then:
uv run protonflow rules test
```

The full process, from analysis to a sorted mailbox, is in
[docs/mail.md](docs/mail.md).

## Working with an AI agent

The repo is meant to be used together with a coding agent (Claude Code,
Codex, …). [AGENTS.md](AGENTS.md) holds its instructions; `CLAUDE.md`
points to it. The agent reads, analyzes and prepares plans, has them
reviewed, and then gives you one line to run, for example
`! uv run protonflow plan approve <plan.json> <filter.sieve>` in Claude Code
(or the same without `!` in a terminal). A window opens that explains each
change in plain words, what an undo could not restore and which review
covers it; you tick what you approve. Without a desktop, the terminal asks
instead.

To let the agent read Pass without your own session, give it a scoped Proton
Pass agent token with access to the Bridge item's vault only:

```sh
pass-cli agent create --vault "<vault>" --expiration 3m protonflow
```

Store the printed token in your OS keychain:

- macOS: `security add-generic-password -s protonflow-pass-agent -a "$USER" -w`
  (paste the token when asked)
- Linux: `secret-tool store --label "protonflow pass agent" service protonflow-pass-agent`
- Windows (PowerShell), encrypted for your Windows user with DPAPI:

  ```powershell
  Add-Type -AssemblyName System.Security
  $token = Read-Host 'Paste the agent token'
  New-Item -ItemType Directory -Force "$HOME\.protonflow" | Out-Null
  [IO.File]::WriteAllBytes("$HOME\.protonflow\pass-agent-token.dpapi", [Security.Cryptography.ProtectedData]::Protect([Text.Encoding]::UTF8.GetBytes($token), $null, 'CurrentUser'))
  ```

Then add to your env file (pick the line for your OS):

```sh
PROTON_PASS_SESSION_DIR=~/.protonflow/pass-session
PROTON_PASS_KEY_PROVIDER=fs
# macOS
PROTONFLOW_PASS_TOKEN_COMMAND=security find-generic-password -s protonflow-pass-agent -w
# Linux
PROTONFLOW_PASS_TOKEN_COMMAND=secret-tool lookup service protonflow-pass-agent
# Windows
PROTONFLOW_PASS_TOKEN_COMMAND=powershell -NoProfile -NonInteractive -Command "Add-Type -AssemblyName System.Security; [Console]::Out.Write([Text.Encoding]::UTF8.GetString([Security.Cryptography.ProtectedData]::Unprotect([IO.File]::ReadAllBytes((Join-Path $HOME '.protonflow\pass-agent-token.dpapi')), $null, 'CurrentUser')))"
```

The tools then log in to that separate session with the token when needed;
your own `pass-cli` session is never touched. `PROTON_PASS_KEY_PROVIDER=fs`
keeps the session key in the session folder, for agents that cannot reach
the OS keychain; keep that folder private. Renew the token with
`pass-cli agent renew` before it expires.

## Development

```sh
uv run python -m unittest discover -s tests   # offline, needs no Bridge or Pass
```

```
protonflow/          Python package (standard library only)
  cli.py             the `protonflow` command
  config.py          per-account settings from the env file
  creds.py           Proton Pass access through pass-cli
  bridge.py          guarded IMAP connection: read-only, or gated by an approved plan
  approval.py        the owner's approval: explains plans and filters, window or terminal
  mail_*.py          one module per command (inventory, snapshot, report, rules, labels, apply, probe, expected, overview)
tests/               unit tests against an in-memory IMAP server
examples/profile/    example rules and expected documents, copied by `init`
docs/
  mail.md                 the mail process and rollout order
  mail-best-practices.md  how to structure Proton Mail (folders, labels, filters)
  write-gate.md           how every write is reviewed, approved, applied and undone
```

See [AGENTS.md](AGENTS.md) for the conventions every change follows.
