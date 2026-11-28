"""Per-account settings from a git-ignored env file.

The env file is `.env` in the repo root unless PROTONFLOW_ENV (or
`protonflow --env FILE`) names another one, e.g. `.env.work` for a second
account. Values already set in the environment win. See `.env.example`.
"""
import os
import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_env_file(path):
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _resolve(value):
    value = pathlib.Path(value).expanduser()
    return value if value.is_absolute() else REPO_ROOT / value


ENV_FILE = _resolve(os.environ.get("PROTONFLOW_ENV", ".env"))
_load_env_file(ENV_FILE)


def get(name, default=None):
    return os.environ.get(name) or default


def require(name):
    value = get(name)
    if not value:
        raise RuntimeError(f"{name} is not set in {ENV_FILE.name}: run `protonflow init` or see .env.example")
    return value


def path(name, default):
    return _resolve(get(name, default))


PASS_CLI = get("PROTONFLOW_PASS_CLI", "pass-cli")
PASS_TOKEN_COMMAND = get("PROTONFLOW_PASS_TOKEN_COMMAND")

DATA_DIR = path("PROTONFLOW_DATA_DIR", "data")
PROFILE_DIR = path("PROTONFLOW_PROFILE_DIR", "profile")


def latest_snapshot():
    """Newest snapshot directory, or raise with a hint."""
    root = DATA_DIR / "snapshots"
    snapshots = sorted(p for p in root.iterdir()
                       if p.is_dir() and not p.name.endswith(".partial")) if root.is_dir() else []
    if not snapshots:
        raise SystemExit(f"no snapshot in {root}: run `protonflow snapshot` first")
    return snapshots[-1]


# Plan ids name directories and journal files on every OS.
PLAN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def repo_relative(path):
    """`path` relative to the repo (POSIX form) when inside it, else absolute."""
    path = pathlib.Path(path).resolve()
    try:
        return path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)
