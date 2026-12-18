"""The migration runner's table-settings step: `loom.chunks`' merge exclusion of its
two text indexes, from `knowledge_text_index_merges`.

A merge builds every skip index of the parts it writes unless the table names the index
in `exclude_materialize_skip_indexes_on_merge`. `chunks` names both text indexes by
default, so inserted parts carry them and merged parts do not, and a literal read scans
the merged parts. With the setting on, the table names none and merges keep both. The
two indexes are one decision: a merge that cannot build one of them fails every merge
of the table.

`apply` runs after the files on every run of `loom migrate` that is not a dry run. It
sends one `MODIFY SETTING` when the table's value differs from the wanted one and
nothing otherwise, and never a `MATERIALIZE`: merged parts written before the change
are built out of band (`scripts/ops/materialize_partitions.py`).
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Callable
from typing import Any

from server.core.ch_names import database
from server.core.errors import caller_text
from server.settings import settings

# Each text index of `loom.chunks` and the column it indexes.
CHUNKS_TEXT_INDEXES = {"content_text": "content_lc", "context_text": "context_lc"}
_SETTING = "exclude_materialize_skip_indexes_on_merge"
_VALUE = re.compile(rf"\b{_SETTING} = '([^']*)'")

ENGINE_SQL = (
    "SELECT engine_full FROM system.tables WHERE database = {db:String} AND name = 'chunks'"
)


def wanted() -> str:
    """The exclusion `knowledge_text_index_merges` asks for: none when merges keep the
    text indexes, both of them otherwise."""
    return "" if settings.knowledge_text_index_merges else ",".join(CHUNKS_TEXT_INDEXES)


def current(engine_full: str) -> str:
    """The exclusion a `system.tables.engine_full` names; '' when it names none."""
    found = _VALUE.search(engine_full)
    return found.group(1) if found else ""


def statement(value: str) -> str:
    """The `ALTER` that sets the exclusion to `value`, one of `wanted`'s two constants."""
    return f"ALTER TABLE loom.chunks MODIFY SETTING {_SETTING} = '{value}'"


def line() -> str:
    """What the wanted value does, as `loom migrate` prints it."""
    if settings.knowledge_text_index_merges:
        return "merges keep the text indexes (knowledge_text_index_merges)"
    return "merges leave out the text indexes (knowledge_text_index_merges off)"


def engine_params() -> dict[str, str]:
    """The parameters of `ENGINE_SQL`."""
    return {"db": database()}


def pending(ch: Any) -> str | None:
    """The `ALTER` this run would send, or None when the table holds the wanted value or
    does not exist yet (a run with `--target` below the table's file)."""
    rows = ch.query(ENGINE_SQL, parameters=engine_params()).result_rows
    if not rows or current(str(rows[0][0])) == wanted():
        return None
    return statement(wanted())


def apply(ch: Any, alter_settings: Callable[[str], dict[str, int]], *, dry: bool = False) -> int:
    """0 when the table holds the wanted value, after setting it when it differed; 1,
    with a line naming `knowledge_text_index_merges`, when the read or the `ALTER`
    fails. `alter_settings` gives the wait settings of the `ALTER`. A `dry` run prints
    the `ALTER` it would send and sends nothing."""
    try:
        stmt = pending(ch)
        if stmt is None:
            return 0
        if dry:
            print(f"  → would send: {stmt}")
            return 0
        ch.command(stmt, settings=alter_settings(stmt))
        print(f"  ✓ loom.chunks: {line()}")
    except Exception as e:  # noqa: BLE001 — a failed step ends the run with a message
        logging.getLogger(__name__).error("chunks merge setting not applied: %s", e)
        print(
            "  ✗ chunks merge setting not applied (knowledge_text_index_merges): " + caller_text(e),
            file=sys.stderr,
        )
        return 1
    return 0
