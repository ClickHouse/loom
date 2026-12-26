"""Which table holds a label's chunk rows.

`loom.code_chunks.embedding` is `Array(BFloat16) CODEC(Quantized('rabitq', 3072, 0))`:
the codec fixes the row width, so a second embedding model of another width cannot write
into the same column. Its rows go to a table created with its own codec width, and
`LOOM_CODE_VECTOR_TABLES` says which: JSON `{"<embedding_model label>": {"table":
"loom.x", "dim": 256}}`. Every label not named there lives in `loom.code_chunks`. The
insert path routes rows by this map, the vector leg reads by it, and the placeholder
rule pads an empty vector to the label's width.

Table names are interpolated into SQL, so they are validated against a strict
identifier grammar here and nowhere else.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from server.core import ch_names

log = logging.getLogger(__name__)

DEFAULT_TABLE = "loom.code_chunks"
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?")
_REFRESH_TARGET_DB = r"\\bREFRESH\\b[^(]*?\\bTO\\s+`?([^`\\s.(]+)`?\\.(?:`[^`]+`|\\w+)"
_REFRESH_TARGET_TABLE = r"\\bREFRESH\\b[^(]*?\\bTO\\s+(?:(?:`[^`]+`|\\w+)\\.)?`?(\\w+)"
_REFRESH_APPEND = r"\\bREFRESH\\b[^(]*\\bAPPEND\\b"


@lru_cache(maxsize=8)
def _parse(raw: str) -> dict[str, tuple[str, int]]:
    raw = (raw or "").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("LOOM_CODE_VECTOR_TABLES must be a JSON object keyed by label")
    out: dict[str, tuple[str, int]] = {}
    for label, spec in data.items():
        if isinstance(spec, str):
            table, dim = spec, 0
        else:
            table, dim = str(spec.get("table") or ""), int(spec.get("dim") or 0)
        if not _IDENT.fullmatch(table):
            raise ValueError(f"LOOM_CODE_VECTOR_TABLES[{label!r}]: bad table name {table!r}")
        if "." not in table:
            table = f"loom.{table}"
        out[str(label)] = (table, dim)
    return out


def _mapping() -> dict[str, tuple[str, int]]:
    from server.settings import settings

    return _parse(settings.code_vector_tables)


def mapping() -> dict[str, tuple[str, int]]:
    """The configured label → (table, dim) map (a copy)."""
    return dict(_mapping())


def code_vector_table(label: str) -> str:
    """Fully qualified table holding `label`'s chunk rows."""
    return _mapping().get(label, (DEFAULT_TABLE, 0))[0]


def vector_dim_for_table(table: str, *, raw: str | None = None) -> int:
    """The vector width a mapped table's codec demands, 0 when unmapped (the
    served model's `embedding_dim` applies)."""
    key = ch_names.split_table(table)
    labels = _mapping() if raw is None else _parse(raw)
    for t, dim in labels.values():
        if ch_names.split_table(t) == key:
            return dim
    return 0


def is_chunks_table(table: str) -> bool:
    key = ch_names.split_table(table)
    return key == ch_names.split_table(DEFAULT_TABLE) or any(
        ch_names.split_table(t) == key for t, _ in _mapping().values()
    )


def reset() -> None:
    """Test hook: drop the parsed map so a settings patch takes effect."""
    _parse.cache_clear()


def refresh_targets_sql(db_expr: str) -> str:
    """Subquery of table names replaced whole by a non-append refreshable materialized
    view in any database whose target database matches `db_expr`."""
    return f"""
        SELECT extract(create_table_query, '{_REFRESH_TARGET_TABLE}')
        FROM system.tables
        WHERE engine = 'MaterializedView'
          AND match(create_table_query, '{_REFRESH_TARGET_TABLE}')
          AND NOT match(create_table_query, '{_REFRESH_APPEND}')
          AND if(
            match(create_table_query, '{_REFRESH_TARGET_DB}'),
            extract(create_table_query, '{_REFRESH_TARGET_DB}'),
            database
          ) = {db_expr}
    """


async def eligible_mapped_tables(
    ch: Any, candidates: Sequence[str]
) -> tuple[list[str], dict[str, str]]:
    """Filter mapped vector tables against live ClickHouse metadata.

    Checks each table in its own database for base-table engine kind, absence of a
    non-append refreshable materialized view targeting that (database, table) from any
    database, and presence of both ``org`` and ``namespace`` columns. Logs a warning
    for every ineligible target and returns ``(eligible, ineligible_reasons)``.
    """
    if not candidates:
        return [], {}
    by_db: dict[str, dict[str, str]] = {}
    for full in candidates:
        db, name = ch_names.split_table(full)
        by_db.setdefault(db, {})[name] = full

    eligible: list[str] = []
    ineligible: dict[str, str] = {}
    refresh_subquery = refresh_targets_sql("{db:String}")
    for db, by_name in sorted(by_db.items()):
        rows = await ch.query_all(
            f"""
            SELECT table, groupUniqArray(name) AS cols
            FROM system.columns
            WHERE database = {{db:String}} AND table IN {{tables:Array(String)}}
              AND table IN (
                SELECT name FROM system.tables
                WHERE database = {{db:String}} AND engine NOT LIKE '%View%'
              )
              AND table NOT IN ({refresh_subquery})
            GROUP BY table
            ORDER BY table
            """,
            {"db": db, "tables": sorted(by_name)},
        )
        rows_by_name = {str(r.get("table") or ""): set(r.get("cols") or []) for r in rows}
        for name in sorted(by_name):
            full = by_name[name]
            if name not in rows_by_name:
                ineligible[full] = (
                    "not an eligible base table (missing, view, or non-append refresh target)"
                )
            elif {"org", "namespace"} <= rows_by_name[name]:
                eligible.append(full)
            else:
                ineligible[full] = "missing org/namespace columns"

    for full, reason in ineligible.items():
        log.warning("LOOM_CODE_VECTOR_TABLES target %s skipped by code erasure: %s", full, reason)
    return eligible, ineligible
