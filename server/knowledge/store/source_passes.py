"""Every statement of `loom.knowledge_source_passes`: one record per ingestion pass of a
document source per copy namespace (`server.knowledge.domain.source_passes`), with its
row builder. A pass is recorded once, so the table is append-only, and its reads ask for
the passes of a page of sources, its source and time leading the key."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, get_args

from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.source_passes import Engine, PassRecord

TABLE = "loom.knowledge_source_passes"
PASSES_MIGRATION = 426  # the migration that creates the table
# The engines a record names: the most rows `last_good` answers of one source in one
# namespace.
_ENGINES = len(get_args(Engine))
# The columns `last_good` answers of each source's newest ok pass per namespace and engine.
_LAST_GOOD = (
    "pass_id",
    "started_at",
    "trigger",
    "full",
    "listed",
    "written",
    "unchanged",
    "retired",
    "failed",
    "withheld",
)


def pass_row(record: PassRecord) -> dict[str, Any]:
    """The one row builder of the table. The identity tuple's last three are '-': a pass
    is the sync worker's, no one's."""
    return {
        "org": record.org,
        "namespace": record.namespace,
        "source_id": record.source_id,
        "home_namespace": record.home_namespace,
        "source_name": record.source_name,
        "pass_id": record.pass_id,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": record.actor,
        "engine": record.engine,
        "trigger": record.trigger,
        "full": record.full,
        "complete": record.complete,
        "status": record.status,
        "started_at": record.started_at,
        "ended_at": record.ended_at,
        "listed": record.listed,
        "written": record.written,
        "unchanged": record.unchanged,
        "retired": record.retired,
        "failed": record.failed,
        "withheld": record.withheld,
        "total_estimate": record.total_estimate,
        "hint_first": record.hint_first,
        "poll_first": record.poll_first,
    }


async def insert(records: Sequence[PassRecord], *, ch: _CHClient | None = None) -> None:
    """One insert of `records`."""
    if records:
        await (ch or _default_client()).insert(TABLE, [pass_row(r) for r in records])


async def last_good(
    org: str,
    namespaces: Sequence[str],
    source_ids: Sequence[str],
    since: datetime,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The newest pass that ended ok at `since` or later of each source of `source_ids`,
    per copy namespace of `namespaces` and engine: its `_LAST_GOOD` columns with
    `source_id`, `namespace`, `engine` and `last_ended_at`, its end. `since` bounds the
    passes read, which the key's time orders within a source. The end takes a name of
    its own: an alias `ended_at` would replace the column inside every `argMax`."""
    if not namespaces or not source_ids:
        return []
    nss, ids = sorted(set(namespaces)), sorted(set(source_ids))
    newest = ", ".join(f"argMax({c}, ended_at) AS {c}" for c in _LAST_GOOD)
    return await (ch or _default_client()).query_all(
        f"SELECT source_id, namespace, engine, max(ended_at) AS last_ended_at, {newest}"
        f" FROM {TABLE}"
        " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
        " AND source_id IN {ids:Array(String)} AND ended_at >= {since:DateTime64(3, 'UTC')}"
        " AND status = 'ok'"
        " GROUP BY source_id, namespace, engine"
        " ORDER BY source_id, namespace, engine LIMIT {limit:UInt32}",
        params={
            "org": org,
            "nss": nss,
            "ids": ids,
            "since": since,
            "limit": len(ids) * len(nss) * _ENGINES,
        },
    )


async def written_since(
    org: str,
    namespaces: Sequence[str],
    source_ids: Sequence[str],
    since: datetime,
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], int]:
    """{(source id, namespace): documents written} by the passes of `source_ids` in
    `namespaces` that ended at `since` or later; a source with no such pass is left out."""
    if not namespaces or not source_ids:
        return {}
    nss, ids = sorted(set(namespaces)), sorted(set(source_ids))
    rows = await (ch or _default_client()).query_all(
        "SELECT source_id, namespace, sum(written) AS written"
        f" FROM {TABLE}"
        " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
        " AND source_id IN {ids:Array(String)} AND ended_at >= {since:DateTime64(3, 'UTC')}"
        " GROUP BY source_id, namespace LIMIT {limit:UInt32}",
        params={"org": org, "nss": nss, "ids": ids, "since": since, "limit": len(ids) * len(nss)},
    )
    return {(str(r["source_id"]), str(r["namespace"])): int(r["written"]) for r in rows}
