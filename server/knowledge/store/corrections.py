"""Every statement over loom.corrections.

A ReplacingMergeTree(version) sorted by (org, namespace, correction_id): the open writes
version 1 and each change the next version of the whole row, so a read takes the latest
with FINAL. Every read names the (org, namespace) prefix and a key or a key range that
holds at most the attempts of one id base.
"""

from __future__ import annotations

from typing import Any

from server.core.repo_base import _CHClient, _default_client

TABLE = "loom.corrections"

COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "correction_id",
    "version",
    "attempt",
    "opened_by",
    "people",
    "report_ids",
    "run_id",
    "inputs",
    "limits",
    "max_idle_s",
    "state",
    "result",
    "reason",
    "stages",
    "cost_usd",
    "plan",
    "plan_sha256",
    "plan_state",
    "plan_items",
    "applied_items",
    "outcomes",
    "decided_by",
    "decision_reason",
    "actor",
    "source_class",
    "opened_at",
    "updated_at",
)
_SELECT = ", ".join(f"`{c}`" for c in COLUMNS)
# A change reads the head another replica just wrote: a stale head would open a second
# attempt beside an open one, or write a second version with the same number.
_SEQUENTIAL = " SETTINGS select_sequential_consistency = 1"


async def insert_version(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """One version of a correction, every column the table declares, inserted
    synchronously so it is written before the call answers; a sequential read on any
    replica then sees it."""
    await (ch or _default_client()).insert(
        TABLE,
        [{c: row[c] for c in COLUMNS}],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def latest(
    org: str, namespace: str, correction_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The latest version of one correction, or None when it does not exist: a point read
    on the full sort key, with sequential consistency."""
    row = await (ch or _default_client()).query_one(
        f"SELECT {_SELECT} FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND correction_id = {id:String}"
        " LIMIT 1" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "id": correction_id},
    )
    return dict(row) if row else None


async def newest_attempt(
    org: str, namespace: str, base: str, base_end: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The latest version of the newest attempt whose id is in [`base`, `base_end`), or
    None when the range holds none: a prefix of the sort key that holds at most 20 rows,
    read with sequential consistency."""
    row = await (ch or _default_client()).query_one(
        f"SELECT {_SELECT} FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND correction_id >= {base:String} AND correction_id < {base_end:String}"
        " ORDER BY correction_id DESC LIMIT 1" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "base": base, "base_end": base_end},
    )
    return dict(row) if row else None
