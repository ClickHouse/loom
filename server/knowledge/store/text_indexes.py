"""The state of `loom.chunks`' two text indexes, which a literal filter of a search reads:
the merge exclusion the table names (`server.core.schema.table_settings`) and the active
parts that lack each index, by the probe `server.core.schema.build_check` describes. The
probe looks up a token no row holds, so it reads index headers and no row."""

from __future__ import annotations

from typing import Any, Protocol

from server.core.schema import build_check, table_settings


class _Reader(Protocol):
    async def query_one(
        self, sql: str, params: dict[str, Any] | None = ...
    ) -> dict[str, Any] | None: ...

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = ...
    ) -> list[dict[str, Any]]: ...


async def merge_exclusion(ch: _Reader) -> str | None:
    """The indexes the table's merges leave out, as its setting names them ('' for none);
    None when the table does not exist."""
    row = await ch.query_one(table_settings.ENGINE_SQL, table_settings.engine_params())
    return None if row is None else table_settings.current(str(row["engine_full"]))


async def parts_lacking(ch: _Reader) -> dict[str, int]:
    """Index name -> the active parts of the table that do not store it."""
    out: dict[str, int] = {}
    for name, column in table_settings.CHUNKS_TEXT_INDEXES.items():
        plan = await ch.query_all(
            build_check.index_probe_sql("loom.chunks", column, in_partition=False)
        )
        explain = "\n".join(str(v) for r in plan for v in r.values())
        out[name] = build_check.parts_lacking_index(explain, name) if explain else 0
    return out
