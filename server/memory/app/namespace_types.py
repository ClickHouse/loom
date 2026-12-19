"""Per-memory_type config lookup against loom.namespace_types, a Postgres table under the
Postgres authority (`server.core.pg_namespace_types`).

Empty values everywhere mean the caller falls back to namespace-level defaults,
so a missing row and a missing service both degrade to the same path.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from server.core import mode_steps, pg, pg_namespace_types
from server.observability import degradations

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TypeConfig:
    """One row from loom.namespace_types."""

    retention_days: int  # 0 ⇒ no per-type override
    dedup_threshold: float | None
    hot_quota: int
    conflict_policy: str  # "" ⇒ inherit namespace default


_EMPTY = TypeConfig(retention_days=0, dedup_threshold=None, hot_quota=0, conflict_policy="")


class DeclaredType(Protocol):
    """A type as a register's `NamespaceTypeConfig` or a snapshot's type declares it."""

    @property
    def memory_type(self) -> str: ...
    @property
    def retention_days(self) -> int: ...
    @property
    def dedup_threshold(self) -> float | None: ...
    @property
    def hot_quota(self) -> int: ...
    @property
    def conflict_policy(self) -> str | None: ...


def declared_row(org: str, namespace: str, cfg: DeclaredType, now: datetime) -> dict[str, Any]:
    """The table's row for one declared type `cfg`, written at `now`."""
    return {
        "org": org,
        "namespace": namespace,
        "memory_type": cfg.memory_type,
        "retention_days": cfg.retention_days,
        "dedup_threshold": cfg.dedup_threshold,
        "hot_quota": cfg.hot_quota,
        "conflict_policy": cfg.conflict_policy or "",
        "created_at": now,
        "updated_at": now,
    }


async def _type_row(org: str, namespace: str, memory_type: str) -> dict[str, Any] | None:
    if pg.enabled():
        return await pg_namespace_types.row(org, namespace, memory_type)
    from server.core.ch import get_client

    row: dict[str, Any] | None = await get_client().query_one(
        """
        SELECT
            retention_days,
            dedup_threshold,
            hot_quota,
            conflict_policy
        FROM loom.namespace_types FINAL
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND memory_type = {mt:String}
        LIMIT 1
        """,
        params={"org": org, "ns": namespace, "mt": memory_type},
    )
    return row


async def get_type_config(
    org: str,
    namespace: str,
    memory_type: str,
    *,
    strict: bool = False,
) -> TypeConfig:
    """Return the config row for (org, namespace, memory_type), or empty when none. A
    failed read answers empty too, unless `strict`: then its error propagates. Under
    Postgres the expiry path reads strictly (`conflicts.type_config_for`), since the type's
    retention_days sets a new row's expiry."""
    if not memory_type:
        return _EMPTY
    try:
        row = await _type_row(org, namespace, memory_type)
    except Exception as e:  # a failed type read falls back to namespace defaults unless strict
        if strict:
            raise
        log.warning("namespace_types lookup failed (%s); falling back to namespace defaults", e)
        return _EMPTY
    if not row:
        return _EMPTY
    return TypeConfig(
        retention_days=int(row.get("retention_days") or 0),
        dedup_threshold=(
            float(row["dedup_threshold"]) if row.get("dedup_threshold") is not None else None
        ),
        hot_quota=int(row.get("hot_quota") or 0),
        conflict_policy=str(row.get("conflict_policy") or ""),
    )


async def _type_rows(org: str, namespace: str) -> list[dict[str, Any]]:
    if pg.enabled():
        return await pg_namespace_types.listed(org, namespace)
    from server.core.ch import get_client

    rows: list[dict[str, Any]] = await get_client().query_all(
        """
        SELECT
            memory_type,
            retention_days,
            dedup_threshold,
            hot_quota,
            conflict_policy
        FROM loom.namespace_types FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
        ORDER BY memory_type
        """,
        params={"org": org, "ns": namespace},
    )
    return rows


async def list_type_configs(
    org: str,
    namespace: str,
) -> list[dict[str, Any]]:
    """Return all rows for one namespace. Used by `namespace.get`."""
    try:
        rows = await _type_rows(org, namespace)
    except Exception as e:  # noqa: BLE001 — a failed type list reads as no types
        degradations.partial("namespace", "type_registry_unread", e)
        log.warning("namespace_types list failed: %s", e)
        return []
    return [
        {
            "memory_type": r["memory_type"],
            "retention_days": int(r.get("retention_days") or 0),
            "dedup_threshold": (
                float(r["dedup_threshold"]) if r.get("dedup_threshold") is not None else None
            ),
            "hot_quota": int(r.get("hot_quota") or 0),
            "conflict_policy": str(r.get("conflict_policy") or ""),
        }
        for r in rows
    ]


_COPY_PAGE = 1000  # not a setting: types a page of the one-time copy reads and inserts


def copy_step(ch: Any, retired: Callable[[list[str]], Awaitable[list[str]]]) -> mode_steps.Step:
    """Under the Postgres authority, the upgrade's one-time step that copies the types into
    the Postgres table a page at a time in key order, leaving a row already copied as it is
    (`pg_namespace_types.copy_rows`). It leaves out the orgs `retired` names among a page's,
    those deleting or deleted: their names are never used again, and their deletion takes
    the ClickHouse rows. No erasure saga reaches the table, which holds no memory content,
    so no saga's scope is left out. The ClickHouse table is left as it was, read by nothing
    under Postgres."""

    async def page(after: str | None) -> mode_steps.Page:
        # The cursor holds the key as JSON text, escaped: a jsonb value holds no NUL, and a
        # memory type ClickHouse-only stored may.
        org, namespace, memory_type = json.loads(after) if after else ("", "", "")
        found = await ch.query_all(
            f"SELECT {', '.join(pg_namespace_types.COLUMNS)} FROM loom.namespace_types FINAL "
            "WHERE (org, namespace, memory_type) > ({o:String}, {ns:String}, {mt:String}) "
            "ORDER BY org, namespace, memory_type LIMIT {n:UInt32}",
            params={"o": org, "ns": namespace, "mt": memory_type, "n": _COPY_PAGE},
        )
        if not found:
            return mode_steps.Page(None, None)
        gone = set(await retired(sorted({str(r["org"]) for r in found})))
        kept = [r for r in found if str(r["org"]) not in gone]

        async def insert(conn: Any) -> int:
            return await pg_namespace_types.copy_rows(conn, kept)

        last = json.dumps([str(found[-1][k]) for k in ("org", "namespace", "memory_type")])
        return mode_steps.Page(insert, last if len(found) == _COPY_PAGE else None)

    return mode_steps.Step(page)
