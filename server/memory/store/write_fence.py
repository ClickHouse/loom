"""Serialize ClickHouse head checks and memory inserts across serving processes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

from server.core import lease_writes, org_quota
from server.core.ch import write_limit_s
from server.core.repo_base import _CHClient
from server.memory.domain.admission import admit
from server.memory.store import suite_gate
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.reads import memory_rows_by_identity_keys
from server.memory.store.rows import IdentityKey, MemoryRow, identity_key, memory_head_state


def _lease_client(ch: _CHClient) -> _CHClient:
    return ch


def _admission_wait_s() -> float:
    return write_limit_s()


def live_heads_added(
    rows: Sequence[Mapping[str, Any]], current: Mapping[IdentityKey, MemoryRow]
) -> dict[str, int]:
    """org → the live heads the rows add over `current`, the heads read for their keys:
    each key's newest row written live over no head or a tombstoned one counts 1, written
    as a tombstone over a live head -1, and a row below its key's head nothing."""
    newest: dict[IdentityKey, Mapping[str, Any]] = {}
    for r in rows:
        key = identity_key(r)
        if key not in newest or int(r["version"]) > int(newest[key]["version"]):
            newest[key] = r
    added: dict[str, int] = {}
    for key, r in newest.items():
        head = current.get(key)
        if head is not None and int(head.version) > int(r["version"]):
            continue
        was = head is not None and head.tombstoned_at is None
        now = r.get("tombstoned_at") is None
        if was != now:
            added[key[0]] = added.get(key[0], 0) + (1 if now else -1)
    return added


def lease_name(key: IdentityKey) -> str:
    encoded = json.dumps(key, ensure_ascii=True, separators=(",", ":")).encode()
    return "memory_insert/" + hashlib.sha256(encoded).hexdigest()


@asynccontextmanager
async def checked_write(
    rows: Sequence[Mapping[str, Any]],
    *,
    expected_heads: Mapping[IdentityKey, MemoryRow | None] | None,
    ch: _CHClient,
    refuse_values: bool = False,
    source_rows: Sequence[Mapping[str, Any]] = (),
    before_send: Callable[[], Awaitable[None]] | None = None,
) -> AsyncIterator[None]:
    """Every value writer takes these fences too, closing the check/insert window.

    A failed send retains its Keeper holders until all admitted inserts expire;
    an old process cannot send an insert after another holder starts its check.
    Extra expected heads are read-only guards fenced and checked with the inserted keys.
    """
    keys = {identity_key(r) for r in rows}
    if expected_heads is not None and not keys.issubset(expected_heads):
        raise ValueError("expected heads must include every inserted key")
    fenced_keys = (set(expected_heads) if expected_heads is not None else keys) | {
        identity_key(row) for row in source_rows
    }
    from server.memory.store import refusals

    guarded_rows = [*rows, *source_rows]
    names = sorted(
        set(
            [lease_name(key) for key in fenced_keys]
            + refusals.fence_names(guarded_rows, forgetting=refuse_values)
        )
    )
    # Before the fences: no fence is held across the read of the suites.
    required = await suite_gate.read(rows, ch)
    async with lease_writes.fenced_many(
        names, ch=_lease_client(ch), wait_s=_admission_wait_s()
    ) as mark:
        current = await memory_rows_by_identity_keys(
            list(fenced_keys), ch=ch, sequential=True, include_tombstoned=True
        )
        admit(rows, current, suite=required)
        if expected_heads is not None:
            # Clock skew lets independent writers choose the same head+2 version.
            if any(
                memory_head_state(current.get(key)) != memory_head_state(head)
                for key, head in expected_heads.items()
            ):
                raise AdmissionContendedError("the memory changed while it was read")
        await refusals.check_clickhouse(ch, guarded_rows)
        # The org's limit, from this read: new heads count as admitted before the insert,
        # deletes once it is in.
        added = live_heads_added(rows, current)
        for org, n in added.items():
            org_quota.check(org, org_quota.MEMORIES, n)
        for org, n in added.items():
            if n > 0:
                org_quota.record(org, org_quota.MEMORIES, n)
        if before_send is not None:
            try:
                await before_send()
            except BaseException:  # No insert was admitted, even if the hook was cancelled.
                for org, n in added.items():
                    if n > 0:
                        org_quota.record(org, org_quota.MEMORIES, -n)
                raise
        mark(True)
        if refuse_values:
            await refusals.record_clickhouse(ch, rows)
        yield
        mark(False)
        for org, n in added.items():
            if n < 0:
                org_quota.record(org, org_quota.MEMORIES, n)
