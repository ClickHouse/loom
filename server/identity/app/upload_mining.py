"""Whether the decision mining worker mines a namespace's uploads (docs/features/knowledge.md,
Mining decisions): the switch `namespace.register` and `collection.settings_set` set in its
registry row, `namespace.get` and `collection.list` serve, and the worker reads each pass.

An older build's `namespace.register` builds the registry row field by field and writes
it without the column, which resets it, so a write that sets the switch waits for every
live replica to run its migration (`admit`)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from typing import Any, Final

from pydantic import BaseModel

from server.auth import machines
from server.core.ch import sequential_reads
from server.identity.store import namespaces as namespaces_repo
from server.knowledge.domain.mining import MINE_UPLOADS_MIGRATION

FIELD: Final = "mine_uploads"


def patch_of(request: BaseModel) -> dict[str, Any]:
    """The registry column `request` sets: its switch when sent; null keeps the stored one,
    so it is no change."""
    sent = getattr(request, FIELD, None)
    return {} if sent is None else {FIELD: bool(sent)}


async def admit(patch: Mapping[str, Any], ch: Any) -> None:
    """Refuse a write of the switch with 503 `rollout_incomplete` until every live replica
    runs its migration (an unread fleet refuses); nothing is read for a write that sets
    none."""
    if FIELD in patch:
        await machines.require_fleet(ch, MINE_UPLOADS_MIGRATION)


def stored(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """A registry row's switch as a write carries it forward: off when absent."""
    return {FIELD: bool((row or {}).get(FIELD))}


async def homes() -> dict[str, list[str]]:
    """org -> its active namespaces whose uploads are mined, in order: one registry read."""
    found: dict[str, list[str]] = defaultdict(list)
    for org, namespace in await namespaces_repo.mining_uploads():
        found[org].append(namespace)
    return dict(found)


async def mines(org: str, namespace: str) -> bool:
    """Whether `namespace`'s uploads are mined, as a replica holding every write of the
    switch reads it now."""
    with sequential_reads():
        rows = await namespaces_repo.directory_columns(
            org, [namespace], ("namespace", "active", FIELD)
        )
    row = rows.get(namespace)
    return row is not None and bool(row.get("active")) and stored(row)[FIELD]
