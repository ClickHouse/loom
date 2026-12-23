"""Load server command modules only after selecting the client-only path."""

from __future__ import annotations

import os
import sys

from server.core.env_file import dotenv_copies, env_file_path


def _load_dotenv_like_the_container(env_file: str | None) -> None:
    """Put every `.env` key in os.environ, as compose's env_file does for the
    container. Pydantic reads only LOOM_* keys; the provider keys read
    straight from os.environ (OPENAI_API_KEY, COHERE_API_KEY, ...) would
    otherwise be unset on the host, and an embedding command would run on
    the fake embedder and write unusable vectors. The shell's own exports
    win, a LOOM_* one in any letter case, as `Settings` matches those names
    (`dotenv_copies`). `env_file` is the one `Settings` reads (`env_file_path`):
    LOOM_ENV_FILE, else `.env` in the working directory (not python-dotenv's upward
    search from this module); None for none. A file it cannot read, decode or copy
    raises, and `load_env_file` stops the command, rather than run it without its keys."""
    if env_file is None:
        return
    os.environ.update(dotenv_copies(env_file))


def load_env_file() -> bool:
    """Load the file `Settings` reads into os.environ (`_load_dotenv_like_the_container`):
    False, with why on stderr, where it cannot be read, decoded or copied, so the caller
    exits 2."""
    env_file = env_file_path()
    try:
        _load_dotenv_like_the_container(env_file)
    except (OSError, ValueError) as e:
        # Unreadable, undecodable, or a value the environment refuses (a NUL byte).
        print(f"✗ cannot load {env_file}: {e}", file=sys.stderr)
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    raw = sys.argv[1:] if argv is None else argv
    if raw[:2] == ["cell", "each"]:
        from server.cli.cell_each_run import main as each_main

        return each_main(raw[2:])
    from server.cli.login import runs_sdk_command

    # SDK commands use their session; Lite's child reads its data directory's file.
    if raw[:1] != ["lite"] and not runs_sdk_command(raw) and not load_env_file():
        return 2
    from server.cli.app import main as server_main

    return server_main(raw)


def lite_main() -> int:
    """`clickhouse-loom-lite [flags]`, the Loom Lite package's command: `loom lite`."""
    return main(["lite", *sys.argv[1:]])
