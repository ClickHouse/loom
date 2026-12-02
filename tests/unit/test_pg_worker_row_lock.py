"""A held worker authority row refuses at once, as the store's own error."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import asyncpg
import pytest

from server.knowledge.store.pg_worker_row_lock import WorkerRowBusy, fetchrow_for_share


@pytest.mark.asyncio
async def test_a_held_row_is_the_store_s_busy_error() -> None:
    conn = Mock(fetchrow=AsyncMock(side_effect=asyncpg.LockNotAvailableError("held")))
    with pytest.raises(WorkerRowBusy):
        await fetchrow_for_share(conn, "SELECT 1 FROM loom.t WHERE k = $1", "k")
    conn.fetchrow.assert_awaited_once_with(
        "SELECT 1 FROM loom.t WHERE k = $1 FOR SHARE NOWAIT", "k"
    )
