"""Repository for loom.org_public_grants: whether an org's grants to `public` serve.

One row per change, ReplacingMergeTree(version) keyed on org, so the newest setting wins;
no row means off. The table is ClickHouse's under either authority: every process keeps
the switch as a grant-cache value, and reads the row by its key
(`server.core.public_grants.row`).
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
