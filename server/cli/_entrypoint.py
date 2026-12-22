"""Load server command modules only after selecting the client-only path."""

from __future__ import annotations

import sys

from server.core.env_file import env_file_path


def _load_dotenv_like_the_container() -> None:
    """Put every `.env` key in os.environ, as compose's env_file does for the
    container. Pydantic reads only LOOM_* keys; the provider keys read
    straight from os.environ (OPENAI_API_KEY, COHERE_API_KEY, ...) would
    otherwise be unset on the host, and an embedding command would run on
    the fake embedder and write unusable vectors. The shell's own exports
    win. The file is the one `Settings` reads: LOOM_ENV_FILE, else `.env` in
    the working directory (not python-dotenv's upward search from this
    module); empty for none."""
    env_file = env_file_path()
    if env_file is None:
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(env_file, override=False)
    except Exception:  # noqa: BLE001 — best effort; pydantic still reads LOOM_*
        pass


def main(argv: list[str] | None = None) -> int:
    raw = sys.argv[1:] if argv is None else argv
    if raw[:2] == ["cell", "each"]:
        from server.cli.cell_each_run import main as each_main

        return each_main(raw[2:])
    from server.cli.login import SDK_COMMANDS

    # SDK commands use their session; Lite's child reads its data directory's file.
    if raw[:1] != ["lite"] and not (raw and raw[0] in SDK_COMMANDS):
        _load_dotenv_like_the_container()
    from server.cli.app import main as server_main

    return server_main(raw)


def lite_main() -> int:
    """`clickhouse-loom-lite [flags]`, the Loom Lite package's command: `loom lite`."""
    return main(["lite", *sys.argv[1:]])
