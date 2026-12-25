"""Load server command modules only after selecting the client-only path."""

from __future__ import annotations

import importlib
import os
import sys

from server.core.env_file import dotenv_copies, env_file_path


def _load_dotenv_like_the_container(env_file: str | None) -> None:
    """Put every `.env` key in os.environ, as compose's env_file does for the
    container. Pydantic reads only LOOM_* keys; the provider keys read
    straight from os.environ (OPENAI_API_KEY, COHERE_API_KEY, ...) would
    otherwise be unset on the host, and an embedding command would refuse
    for its missing key. The shell's own exports win, a LOOM_* one in any letter
    case, as `Settings` matches those names (`dotenv_copies`). `env_file` is the one
    `Settings` reads (`env_file_path`): LOOM_ENV_FILE, else `.env` in the working
    directory (not python-dotenv's upward search from this module); None for none.
    A file it cannot read, decode or copy raises, and `main` stops the command,
    rather than run it without its keys."""
    if env_file is None:
        return
    os.environ.update(dotenv_copies(env_file))


# The variables naming the files `server.settings` reads at import besides the environment:
# the dotenv file and the YAML settings file. Empty reads none (`server.core.env_file`).
_SETTINGS_FILES = ("LOOM_ENV_FILE", "LOOM_SETTINGS_FILE")


def _load_settings_without_their_files() -> None:
    """Import `server.settings` with LOOM_ENV_FILE and LOOM_SETTINGS_FILE empty, so its
    process-wide `settings` reads neither file: Lite and the SDK's commands take nothing
    from it that those files should set (Lite loads its own, `lite._settings`), and a file
    that is missing or does not decode would end them in a traceback. Both are put back
    before the command runs: Lite chooses its own files by them (`lite._env_file`) and
    hands them to the server it starts."""
    held = {name: os.environ.get(name) for name in _SETTINGS_FILES}
    os.environ.update(dict.fromkeys(_SETTINGS_FILES, ""))
    try:
        importlib.import_module("server.settings")
    finally:
        for name, value in held.items():
            if value is None:
                del os.environ[name]
            else:
                os.environ[name] = value


def main(argv: list[str] | None = None) -> int:
    raw = sys.argv[1:] if argv is None else argv
    if raw[:2] == ["cell", "each"]:
        from server.cli.cell_each_run import main as each_main

        return each_main(raw[2:])
    from server.cli.login import runs_sdk_command

    # SDK commands use their session; Lite reads its data directory's file (`lite._settings`).
    if raw[:1] == ["lite"] or runs_sdk_command(raw):
        _load_settings_without_their_files()
    else:
        env_file = env_file_path()
        try:
            _load_dotenv_like_the_container(env_file)
        except (OSError, ValueError) as e:
            # Unreadable, undecodable, or a value the environment refuses (a NUL byte).
            print(f"✗ cannot load {env_file}: {e}", file=sys.stderr)
            return 2
    from server.cli.app import main as server_main

    return server_main(raw)


def lite_main() -> int:
    """`clickhouse-loom-lite [flags]`, the Loom Lite package's command: `loom lite`."""
    return main(["lite", *sys.argv[1:]])
