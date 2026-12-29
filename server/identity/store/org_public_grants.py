"""Repository for loom.org_public_grants: whether an org's grants to `public` serve.

One row per change, ReplacingMergeTree(version) keyed on org, so the newest setting wins;
no row means off. The table is ClickHouse's under either authority: every process keeps
the switch as a grant-cache value (`server.core.public_grants`), read by key at a change.
"""

from __future__ import annotations

from typing import Any

from server.core import governance_journal
from server.core.public_grants import TABLE
from server.core.repo_base import _CHClient, _default_client


async def insert_row(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """Write one setting, journalled (a switch turned on widens access), committed before
    it returns (the next read must see it)."""

    async def write() -> None:
        client = ch or _default_client()
        await client.insert(TABLE, [row], settings={"async_insert": 0, "wait_for_async_insert": 1})

    await governance_journal.governed_write(TABLE, [row], write)


async def get(org: str, *, ch: _CHClient | None = None) -> dict[str, Any] | None:
    """The org's current setting; None when it was never set."""
    ch = ch or _default_client()
    row: dict[str, Any] | None = await ch.query_one(
        "SELECT enabled, reason, updated_by, updated_at "
        "FROM loom.org_public_grants FINAL "
        "WHERE org = {org:String} LIMIT 1",
        params={"org": org},
    )
    return row
