"""The files configuration loads from: the dotenv file and the YAML settings file.

Lives in core, not settings, so the CLI can load the file into os.environ
before anything imports `server.settings` (whose load reads provider keys
from the environment).
"""

from __future__ import annotations

import os


def env_file_path() -> str | None:
    """LOOM_ENV_FILE, else `.env` in the working directory; empty reads none."""
    path = os.environ.get("LOOM_ENV_FILE", ".env")
    return os.path.expanduser(path) if path else None


# The values of PYTHON_DOTENV_DISABLED that python-dotenv's `load_dotenv` reads as true.
_DOTENV_DISABLED = frozenset({"1", "true", "t", "yes", "y"})


def dotenv_copies(env_file: str) -> dict[str, str]:
    """The names and values the `loom` CLI copies from `env_file` into os.environ: those
    python-dotenv's `load_dotenv(env_file, override=False)` sets (none while
    PYTHON_DOTENV_DISABLED is true, and `${VAR}` filled from the environment first),
    less one beside a LOOM_* name the environment holds in another letter case, which
    `Settings` would read in place of the shell's. Lite reads here which provider key
    the server it starts gets."""
    from dotenv.main import DotEnv

    if os.environ.get("PYTHON_DOTENV_DISABLED", "").casefold() in _DOTENV_DISABLED:
        return {}
    held = {name.upper() for name in os.environ if name.upper().startswith("LOOM_")}
    read = DotEnv(env_file, encoding="utf-8", override=False).dict()
    return {
        name: value
        for name, value in read.items()
        if value is not None and name not in os.environ and name.upper() not in held
    }


def settings_file_path(from_dotenv: str | None) -> str | None:
    """The YAML settings file LOOM_SETTINGS_FILE names: in the environment, else
    `from_dotenv`, the value the loaded dotenv file gives it (the CLI and compose copy
    that file into the environment, so every process must read it the same way); unset
    or empty reads none. No default path: a `loom.yaml` in whatever directory the
    `loom` CLI runs in is not the server's."""
    if "LOOM_SETTINGS_FILE" in os.environ:
        return os.environ["LOOM_SETTINGS_FILE"] or None
    return from_dotenv or None
