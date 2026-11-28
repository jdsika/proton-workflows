# Giving an AI agent its own Proton Pass access

An agent should not use your own `pass-cli` login. Give it a token for the
vault that holds the Bridge item, and nothing else:

```sh
pass-cli agent create --vault "<vault>" --expiration 3m protonflow
```

`pass-cli agent create --help` explains the expiration format.

## 1. Store the token in your OS keychain

- **macOS:** `security add-generic-password -s protonflow-pass-agent -a "$USER" -w`
  (paste the token when asked).
- **Linux:** `secret-tool store --label "protonflow pass agent" service protonflow-pass-agent`
- **Windows** (PowerShell; the token is encrypted for your Windows user):

  ```powershell
  Add-Type -AssemblyName System.Security
  $token = Read-Host 'Paste the agent token'
  New-Item -ItemType Directory -Force "$HOME\.protonflow" | Out-Null
  [IO.File]::WriteAllBytes("$HOME\.protonflow\pass-agent-token.dpapi", [Security.Cryptography.ProtectedData]::Protect([Text.Encoding]::UTF8.GetBytes($token), $null, 'CurrentUser'))
  ```

## 2. Add it to your env file

Use the line for your OS:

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

When a tool needs Pass, it logs in to this separate session with the token;
your own `pass-cli` session is never touched.

- `PROTON_PASS_KEY_PROVIDER=fs` keeps the session key in the session folder,
  for agents that cannot reach the OS keychain. Keep that folder private.
- Renew the token with `pass-cli agent renew` before it expires.

Then check the chain: `uv run protonflow doctor` shows the agent session in its
`pass-cli session` line.
