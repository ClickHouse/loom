"""The ClickHouse reads that copy the suite rows of a build that writes ClickHouse alone
(`id` '') into Postgres, and that find each Postgres row's ClickHouse twin: the backfill
(`server/knowledge/workers/suites_backfill.py`) and `loom erasure-re-verify`.

A copied row's id is derived from its columns (`derived_id`), the same way by every
reader, so a second copy of a row conflicts with the first and inserts nothing."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from server.core.ch import sequential_reads
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.store import pg_suites

# Each ClickHouse suite table: its Postgres table and the column that stamps a row.
TABLES = {
    "loom.knowledge_suites": ("loom.suite_revisions", "written_at"),
    "loom.knowledge_suite_results": ("loom.suite_result_sets", "recorded_at"),
    "loom.knowledge_suite_drafts": ("loom.suite_drafts", "drafted_at"),
}
# The namespace of every derived id; fixed, so every build derives the same one.
_COPY_IDS = uuid.UUID("4f3c2a6e-7d1b-5c8e-9a0f-1b2c3d4e5f60")
# Namespaces one page of the backfill's walk names.
_PAGE = 500  # not a setting: a page of keys, not of rows


def derived_id(table: str, row: dict[str, Any]) -> str:
    """The id of a copy of `row`, a row of `table` its writer sent with no id."""
    columns = pg_suites.TABLES[TABLES[table][0]]
    values = [_plain(row[c]) for c in columns]
    return str(uuid.uuid5(_COPY_IDS, json.dumps([table, values], sort_keys=True)))


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return to_naive_utc(value).isoformat(timespec="milliseconds")
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    return value


async def tail_namespaces(
    start: datetime | None, after: tuple[str, str], *, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """The next page of `(org, namespace)` after `after` holding a row of a ClickHouse-
    only build stamped at or after `start` (every such row when None), in key order."""
    ch = ch or _default_client()
    since = "" if start is None else " AND {stamp} >= {{start:DateTime64(3)}}"
    branches = [
        f"SELECT DISTINCT org, namespace FROM {table} WHERE id = ''{since.format(stamp=stamp)} "
        "AND (org, namespace) > ({org:String}, {ns:String})"
        for table, (_, stamp) in TABLES.items()
    ]
    params: dict[str, Any] = {"org": after[0], "ns": after[1], "lim": _PAGE}
    if start is not None:
        params["start"] = to_naive_utc(start)
    rows = await ch.query_all(
        "SELECT DISTINCT org, namespace FROM ("
        + " UNION ALL ".join(branches)
        + ") ORDER BY org, namespace LIMIT {lim:UInt32}",
        params=params,
    )
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


async def tail_rows(
    table: str, org: str, namespace: str, start: datetime | None, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's rows of `table` a ClickHouse-only build sent, stamped at or after
    `start` (all when None), each with its derived `id`; sequentially consistent."""
    ch = ch or _default_client()
    columns = pg_suites.TABLES[TABLES[table][0]]
    where = "org = {org:String} AND namespace = {ns:String} AND id = ''"
    params: dict[str, Any] = {"org": org, "ns": namespace}
    if start is not None:
        where += f" AND {TABLES[table][1]} >= {{start:DateTime64(3)}}"
        params["start"] = to_naive_utc(start)
    with sequential_reads():
        rows = await ch.query_all(
            f"SELECT {', '.join(columns)} FROM {table} WHERE {where}", params=params
        )
    return [{**row, "id": derived_id(table, row)} for row in rows]


async def twin_ids(
    table: str, org: str, namespace: str, *, ch: _CHClient | None = None
) -> set[str]:
    """The id of every row `table` holds in the namespace: its own, or for a row sent
    with none the id its copy has."""
    ch = ch or _default_client()
    columns = pg_suites.TABLES[TABLES[table][0]]
    with sequential_reads():
        rows = await ch.query_all(
            f"SELECT id, {', '.join(columns)} FROM {table} "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            params={"org": org, "ns": namespace},
        )
    return {str(r["id"]) or derived_id(table, r) for r in rows}
