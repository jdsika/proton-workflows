"""Per-person settings from a git-ignored .env file.

The repo holds no personal data. Everything person-specific (Pass vault and
item names, local paths, where the personal profile lives) comes from `.env`
or the environment, and secrets come from Proton Pass. See `.env.example`.
"""
import os
import pathlib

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
        # The real environment wins over .env.
        os.environ.setdefault(key, value)


_load_env_file(pathlib.Path(os.environ.get("PROTONFLOW_ENV", REPO_ROOT / ".env")))


def get(name, default=None):
    return os.environ.get(name) or default


def require(name):
    value = get(name)
    if not value:
        raise RuntimeError(f"{name} is not set: copy .env.example to .env and fill it in")
    return value


def path(name, default):
    value = pathlib.Path(get(name, default))
    return value if value.is_absolute() else REPO_ROOT / value


# Proton Pass access. A helper wraps pass-cli (e.g. an isolated agent session);
# without one, pass-cli is called directly with your own logged-in session.
PASS_HELPER = get("PROTONFLOW_PASS_HELPER")
PASS_CLI = get("PROTONFLOW_PASS_CLI", "pass-cli")

# Local, git-ignored locations.
DATA_DIR = path("PROTONFLOW_DATA_DIR", "data")
PROFILE_DIR = path("PROTONFLOW_PROFILE_DIR", "profile")
