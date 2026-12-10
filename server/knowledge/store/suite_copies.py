"""The ClickHouse reads that copy the suite rows of a build that writes ClickHouse alone
(`id` '') into Postgres when this build boots (`server/knowledge/app/suites_boot.py`),
and that find each Postgres row's ClickHouse twin for the boot's clean-up after an
erasure such a build ran.

A copied row's id is derived from its columns (`derived_id`), the same way by every
reader, so a second copy of a row conflicts with the first and inserts nothing."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any, NamedTuple

from server.core.ch import sequential_reads
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.store import pg_suites


class Table(NamedTuple):
    """A ClickHouse suite table: its Postgres table, the column that stamps a row, its
    sort key after `(org, namespace)` with each column's type, and the rows one page of
    the copy reads."""

    pg_table: str
    stamp: str
    key: tuple[tuple[str, str], ...]
    page_rows: int


TABLES = {
    # A revision holds up to 200 cases of a few kB each.
    "loom.knowledge_suites": Table(
        "loom.suite_revisions", "written_at", (("suite", "String"), ("revision", "UInt32")), 20
    ),
    "loom.knowledge_suite_results": Table(
        "loom.suite_result_sets",
        "recorded_at",
        (("memory_key", "String"), ("suite", "String"), ("recorded_at", "DateTime64(3)")),
        1000,
    ),
    "loom.knowledge_suite_drafts": Table(
        "loom.suite_drafts",
        "drafted_at",
        (("suite", "String"), ("case_id", "String"), ("drafted_at", "DateTime64(3)")),
        1000,
    ),
}
# The namespace of every derived id; fixed, so every build derives the same one.
_COPY_IDS = uuid.UUID("4f3c2a6e-7d1b-5c8e-9a0f-1b2c3d4e5f60")
# Namespaces one page of the copy's walk names.
_PAGE = 500  # not a setting: a page of keys, not of rows


def derived_id(table: str, row: dict[str, Any]) -> str:
    """The id of a copy of `row`, a row of `table` its writer sent with no id."""
    columns = pg_suites.TABLES[TABLES[table].pg_table]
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
        f"SELECT DISTINCT org, namespace FROM {table} WHERE id = ''"
        f"{since.format(stamp=spec.stamp)} AND (org, namespace) > ({{org:String}}, {{ns:String}})"
        for table, spec in TABLES.items()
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


async def tail_page(
    table: str,
    org: str,
    namespace: str,
    start: datetime | None,
    after: tuple[Any, ...] | None,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The next page of the namespace's rows of `table` a ClickHouse-only build sent,
    stamped at or after `start` (all when None), past the sort key `after` (from the
    first when None), in key order, each with its derived `id`; sequentially
    consistent. A page holds `page_rows` rows and every row that ties with its last, so
    the next page starts past that key."""
    ch = ch or _default_client()
    spec = TABLES[table]
    columns = pg_suites.TABLES[spec.pg_table]
    where = "org = {org:String} AND namespace = {ns:String} AND id = ''"
    params: dict[str, Any] = {"org": org, "ns": namespace}
    if start is not None:
        where += f" AND {spec.stamp} >= {{start:DateTime64(3)}}"
        params["start"] = to_naive_utc(start)
    if after is not None:
        where += f" AND ({_past(spec.key)})"
        params |= {f"k{i}": _bound(v) for i, v in enumerate(after)}
    order = ", ".join(name for name, _ in spec.key)
    with sequential_reads():
        rows = await ch.query_all(
            f"SELECT {', '.join(columns)} FROM {table} WHERE {where} "
            f"ORDER BY {order} LIMIT {spec.page_rows} WITH TIES",
            params=params,
        )
    return [{**row, "id": derived_id(table, row)} for row in rows]


def _past(key: tuple[tuple[str, str], ...]) -> str:
    """The rows past the key `{k0}, {k1}, ...`, spelled as the comparisons the primary
    key index reads: `a > k0 OR (a = k0 AND b > k1) OR ...`."""
    terms = []
    for i, (name, kind) in enumerate(key):
        same = [f"{n} = {{k{j}:{t}}}" for j, (n, t) in enumerate(key[:i])]
        terms.append("(" + " AND ".join([*same, f"{name} > {{k{i}:{kind}}}"]) + ")")
    return " OR ".join(terms)


def _bound(value: Any) -> Any:
    return to_naive_utc(value) if isinstance(value, datetime) else value


def key_of(table: str, row: dict[str, Any]) -> tuple[Any, ...]:
    """`row`'s sort key after `(org, namespace)`, as `tail_page` takes it."""
    return tuple(row[name] for name, _ in TABLES[table].key)


async def twin_ids(
    table: str, org: str, namespace: str, *, ch: _CHClient | None = None
) -> set[str]:
    """The id of every row `table` holds in the namespace: its own id, read in one
    pass; for a row sent with none, the id its copy has, derived a page at a time
    (`tail_page`)."""
    ch = ch or _default_client()
    with sequential_reads():
        rows = await ch.query_all(
            f"SELECT id FROM {table} "
            "WHERE org = {org:String} AND namespace = {ns:String} AND id != ''",
            params={"org": org, "ns": namespace},
        )
    ids = {str(r["id"]) for r in rows}
    after = None
    while True:
        page = await tail_page(table, org, namespace, None, after, ch=ch)
        ids.update(r["id"] for r in page)
        if len(page) < TABLES[table].page_rows:
            return ids
        after = key_of(table, page[-1])
