"""Repository for instance transfers (migration 140): the ledger `loom.instance_transfers`,
one row per transfer version read with FINAL; the bytes of a stored bundle,
`loom.instance_transfer_parts`; and `loom.instance_transfer_orgs`, the orgs each stored
bundle carries, which an erasure of an org reads to drop it."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from server.core.datetimes import naive_utc_now
from server.core.repo_base import _CHClient, _default_client

LEDGER = "loom.instance_transfers"
PARTS = "loom.instance_transfer_parts"
ORGS = "loom.instance_transfer_orgs"
COLUMNS = (
    "id",
    "version",
    "kind",
    "status",
    "requested_by",
    "orgs",
    "namespaces",
    "bundle_id",
    "map_yaml",
    "apply",
    "expect_plan",
    "parts",
    "size",
    "sha256",
    "result",
    "error",
    "attempts",
    "created_at",
    "updated_at",
    "expires_at",
)
# Committed before the call returns: the next read, a poll or the worker, must see it.
_SYNC = {"async_insert": 0, "wait_for_async_insert": 1}


# How much earlier than a transfer's creation an erasure's stamp may read and still count
# as requested after it: the two stamps come from different hosts' clocks.
_CLOCK_MARGIN = timedelta(minutes=5)  # not a setting: a bound on clock skew, not a policy


def new_row(
    kind: str, status: str, requested_by: str, retention_hours: int, **fields: Any
) -> dict[str, Any]:
    """The first version of a transfer; `fields` sets the columns it names."""
    now = naive_utc_now()
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "version": time.time_ns(),
        "kind": kind,
        "status": status,
        "requested_by": requested_by,
        "orgs": [],
        "namespaces": [],
        "bundle_id": "",
        "map_yaml": "",
        "apply": False,
        "expect_plan": "",
        "parts": 0,
        "size": 0,
        "sha256": "",
        "result": "",
        "error": "",
        "attempts": 0,
        "created_at": now,
        "updated_at": now,
        "expires_at": now + timedelta(hours=retention_hours),
    }
    if unknown := set(fields) - set(row):
        raise TypeError(f"not a transfer column: {sorted(unknown)}")
    return {**row, **fields}


def next_row(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """The transfer's next version: a version above the row's even when this clock runs
    behind the one that wrote it."""
    return {
        **row,
        **changes,
        "version": max(time.time_ns(), int(row["version"]) + 1),
        "updated_at": naive_utc_now(),
    }


async def write(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """One version of a transfer, every column given (`COLUMNS`)."""
    ch = ch or _default_client()
    await ch.insert(LEDGER, [{c: row[c] for c in COLUMNS}], settings=_SYNC)


async def get(transfer_id: str, *, ch: _CHClient | None = None) -> dict[str, Any] | None:
    ch = ch or _default_client()
    row: dict[str, Any] | None = await ch.query_one(
        f"SELECT {', '.join(COLUMNS)} FROM {LEDGER} FINAL WHERE id = {{id:String}} LIMIT 1",
        params={"id": transfer_id},
    )
    return row


async def recent(limit: int, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The newest transfers first, deleted ones left out."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {', '.join(COLUMNS)} FROM {LEDGER} FINAL WHERE status != 'deleted' "
        "ORDER BY created_at DESC LIMIT {limit:UInt32}",
        params={"limit": limit},
    )
    return rows


async def open_transfers(limit: int, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """Transfers the worker has to run, oldest first: queued ones, and running ones whose
    run may have stopped (its lease tells)."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {', '.join(COLUMNS)} FROM {LEDGER} FINAL WHERE status IN ('queued', 'running') "
        "ORDER BY created_at LIMIT {limit:UInt32}",
        params={"limit": limit},
    )
    return rows


async def put_part(
    transfer_id: str,
    seq: int,
    data: bytes,
    expires_at: datetime,
    *,
    ch: _CHClient | None = None,
) -> None:
    ch = ch or _default_client()
    await ch.insert(
        PARTS,
        [{"transfer_id": transfer_id, "seq": seq, "data": data, "expires_at": expires_at}],
        settings=_SYNC,
    )


async def part(transfer_id: str, seq: int, *, ch: Any = None) -> bytes:
    """One part's bytes; empty when the transfer holds no such part (a stored part never
    is). Any copy: a retried part is the same bytes."""
    ch = ch or _default_client()
    data: bytes = await ch.raw_bytes(
        f"SELECT data FROM {PARTS} WHERE transfer_id = {{id:String}} AND seq = {{seq:UInt32}} "
        "LIMIT 1 FORMAT RawBLOB",
        {"id": transfer_id, "seq": seq},
    )
    return data


async def held_parts(transfer_id: str, *, ch: _CHClient | None = None) -> list[int]:
    """The part numbers a transfer holds, in order."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"SELECT DISTINCT seq FROM {PARTS} WHERE transfer_id = {{id:String}} ORDER BY seq",
        params={"id": transfer_id},
    )
    return [int(r["seq"]) for r in rows]


@asynccontextmanager
async def bundle_bytes(transfer_id: str, *, ch: Any = None) -> AsyncIterator[AsyncIterator[bytes]]:
    """The stored bundle's bytes, its parts in order, as one stream."""
    ch = ch or _default_client()
    async with ch.raw_stream(
        f"SELECT data FROM {PARTS} FINAL WHERE transfer_id = {{id:String}} ORDER BY seq "
        "FORMAT RawBLOB",
        {"id": transfer_id},
    ) as raw:
        yield raw


async def index_orgs(
    transfer_id: str, orgs: Sequence[str], expires_at: datetime, *, ch: _CHClient | None = None
) -> None:
    """Name each org the transfer's stored bundle carries, for an erasure of it."""
    ch = ch or _default_client()
    await ch.insert(
        ORGS,
        [{"org": o, "transfer_id": transfer_id, "expires_at": expires_at} for o in sorted(orgs)],
        settings=_SYNC,
    )


async def drop_bundle(transfer_id: str, *, ch: _CHClient | None = None) -> None:
    """Delete a transfer's stored bundle, then the rows that name its orgs."""
    ch = ch or _default_client()
    for table in (PARTS, ORGS):
        await ch.execute(
            f"DELETE FROM {table} WHERE transfer_id = {{id:String}}",
            params={"id": transfer_id},
        )


async def erased_since(
    orgs: Sequence[str], since: datetime, *, ch: _CHClient | None = None
) -> list[str]:
    """Ids of erasures of `orgs` requested at or after `since`, whatever their status: a
    bundle stored since may hold what they delete."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        "SELECT toString(id) AS id FROM loom.erasure_requests FINAL "
        "WHERE org IN {orgs:Array(String)} AND requested_at >= {since:DateTime} "
        "ORDER BY id LIMIT 10",
        params={"orgs": list(orgs), "since": (since - _CLOCK_MARGIN).replace(microsecond=0)},
    )
    return [str(r["id"]) for r in rows]
