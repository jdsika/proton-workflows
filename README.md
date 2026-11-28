# protonflow

Sort your Proton Mail with rules you write once:

- **analyze** the mailbox,
- **generate** a Proton filter for new mail,
- **re-file** existing mail through plans you review and approve, every change journaled and undoable.

Your settings, rules and mail data stay on your computer; nothing personal goes into git.

## You need

- [Proton Mail Bridge](https://proton.me/mail/bridge), signed in and running.
- [pass-cli](https://protonpass.github.io/pass-cli/get-started/installation/), logged in once with `pass-cli login`.
- [uv](https://docs.astral.sh/uv/getting-started/installation/):
  - macOS / Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`
  - Windows: `winget install --id=astral-sh.uv -e`

  uv brings the right Python (3.13) itself.

Every command below is the same on macOS, Linux and Windows.

## Set up

```sh
git clone https://github.com/jdsika/proton-workflows.git
cd proton-workflows
uv run protonflow init       # creates .env, profile/ and data/
```

1. In `.env`, set the Proton Pass vault and a title for your Bridge item.
2. Copy the values from Bridge (*Settings → your account → Mailbox details*) into Proton Pass:
   ```sh
   uv run protonflow pass-item
   ```
   Run it in your own terminal, because it asks for the Bridge password. That is Bridge's mailbox password, not your Proton password.
3. Check that everything works. This is read-only:
   ```sh
   uv run protonflow doctor
   ```

For another account, use its own settings file, `--env .env.work`, before every command, starting with `init`.

## Use it with an AI agent

The repo is made for a coding agent such as Claude Code or Codex; [AGENTS.md](AGENTS.md) tells the agent what it may do.

- The agent analyzes your mailbox and proposes rules and plans.
- An independent reviewer checks every plan.
- You then get one line to approve it. In Claude Code, prefix it with `!`:
  ```sh
  uv run protonflow plan approve <plan.json> <filter.sieve>
  ```
- A window explains each change in plain words: what changes, what an undo could not restore, and which review covers it. You tick what you approve. Without a desktop, the terminal asks instead.
- Nothing changes in your mailbox without that approval.

So that the agent does not use your own Pass login, give it a scoped token: see [docs/agent-setup.md](docs/agent-setup.md).

## Commands

| Command | Does | Changes mail? |
|---|---|---|
| `init`, `pass-item`, `doctor` | set up an account and check it | no |
| `snapshot`, `report`, `inventory` | read and summarize the mailbox | no |
| `rules test` / `rules sieve` | try the rules / generate the filter | no |
| `rules plan`, `rules refile`, `labels clear` | write a plan | no |
| `plan check` / `plan approve` | check a plan or filter / approve it (you) | no |
| `plan apply` / `plan undo` | carry out an approved plan / reverse it | **yes** |
| `probe`, `expected`, `overview` | verify the result | no |

`uv run protonflow --help` lists everything, and `uv run protonflow <command> --help` shows the options of one command.

## More

- [docs/mail.md](docs/mail.md): the process, step by step.
- [docs/mail-best-practices.md](docs/mail-best-practices.md): folders, labels and filters in Proton Mail.
- [docs/write-gate.md](docs/write-gate.md): how changes are reviewed, approved, applied and undone.
- Development: `uv run python -m unittest discover -s tests` runs offline and needs no Bridge or Pass. The conventions are in [AGENTS.md](AGENTS.md).
