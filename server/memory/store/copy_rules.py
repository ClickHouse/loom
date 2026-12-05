"""Copy-rule rows (`loom.memory_copy_rules`): one live or tombstoned row a rule id.

Every read is `FINAL` on the full sort-key prefix with sequential consistency and is
never cached, so a pause or a delete holds at the next call on every replica.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core.ch import sequential_reads
from server.core.repo_base import _CHClient, _default_client

TABLE = "loom.memory_copy_rules"
_COLUMNS = (
    "org, namespace, rule_id, revision, owner, enabled, from_namespace, conditions, "
    "created_at, updated_at, tombstoned_at, version"
)
_AT = "org = {org:String} AND namespace = {ns:String}"


def rule_row(
    *,
    org: str,
    namespace: str,
    rule_id: str,
    revision: int,
    owner: str,
    enabled: bool,
    from_namespace: str,
    conditions: str,
    created_at: datetime,
    updated_at: datetime,
    tombstoned_at: datetime | None,
    version: int,
) -> dict[str, Any]:
    """A whole version row: under FINAL the newest row of a rule is served as it is, so
    a row that left a column out would store that column's default."""
    return {
        "org": org,
        "namespace": namespace,
        "rule_id": rule_id,
        "revision": revision,
        "owner": owner,
        "enabled": enabled,
        "from_namespace": from_namespace,
        "conditions": conditions,
        "created_at": created_at,
        "updated_at": updated_at,
        "tombstoned_at": tombstoned_at,
        "version": version,
    }


def tombstoned(row: dict[str, Any], *, at: datetime, version: int) -> dict[str, Any]:
    """`row` as its tombstone: every column carried, so a later save over the id reads
    the revision it must pass."""
    return rule_row(**{**row, "updated_at": at, "tombstoned_at": at, "version": version})


async def find(
    org: str, namespace: str, rule_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The stored row of `rule_id`, a tombstoned one included."""
    with sequential_reads():
        return await (ch or _default_client()).query_one(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
            f"WHERE {_AT} AND rule_id = {{rule_id:String}} LIMIT 1",
            params={"org": org, "ns": namespace, "rule_id": rule_id},
        )


async def live_count(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    with sequential_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT count() AS n FROM {TABLE} FINAL WHERE {_AT} AND tombstoned_at IS NULL",
            params={"org": org, "ns": namespace},
        )
    return int(row["n"]) if row else 0


async def list_live(
    org: str, namespace: str, limit: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's live rules, by `rule_id`."""
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE {_AT} AND tombstoned_at IS NULL "
            "ORDER BY rule_id LIMIT {lim:UInt32}",
            params={"org": org, "ns": namespace, "lim": limit},
        )


async def insert(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    await (ch or _default_client()).insert(
        TABLE,
        [{column: row[column] for column in _COLUMNS.split(", ")}],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def next_rule_version(org: str, namespace: str, rule_id: str) -> int:
    from server.core.versions import next_version

    return await next_version(
        _default_client(), TABLE, {"org": org, "namespace": namespace, "rule_id": rule_id}
    )
