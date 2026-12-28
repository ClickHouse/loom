"""The SQL surface shows nothing of a row written from per-item reads, in this process over
HTTP on a server that requires a token (`per_item_writes.around_a_read`), to SQL users that
`loom sql-access` granted `eng` and the whole org, until the row is disclosed.

Neither x's labelled note nor x's kept note has a row or a version in `sql_v1_memories` or
`sql_v1_memory_history`. The key x revised into the shadow shows no version in either view,
its earlier version in `eng` included. The key x kept a row of beside the shared one reads
as before, as does bot w's plain write. The ledger rows of x's four writes after the read
carry no key. Once x discloses its labelled note and its labelled revision
(`disclosure_world`), both read in `eng`, and the revised key shows every version there.
The cases read the stored rows from ClickHouse, so they skip under the Postgres authority,
as `served` does.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.cli.sql_access import _login_check
from server.insights.app import sql_access
from server.insights.domain.sql_surface import Scope
from server.observability import events
from tests.integration._resources import ch_client_from_env
from tests.integration.disclosure_world import Disclosing, disclosing  # noqa: F401 — fixture reuse
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    ENG,
    PerItemWorld,
    Writes,
    around_a_read,
    labelled_reads,
    per_item,
    served,
    writes,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.lite_differs(
        "SQL access runs as separate ClickHouse users, which chDB does not have"
    ),
]

CURRENT = "SELECT namespace, memory_key, user_id FROM loom.sql_v1_memories"
HISTORY = (
    "SELECT namespace, memory_key, user_id, tombstoned_at IS NOT NULL "
    "FROM loom.sql_v1_memory_history"
)
LEDGER = (
    "SELECT request_id, memory_key FROM loom.sql_v1_agent_events WHERE operation = 'memory.set'"
)


def _rows(client: Any, sql: str) -> list[tuple[Any, ...]]:
    return sorted(tuple(r) for r in client.query(sql).result_rows)


@asynccontextmanager
async def _reader(w: PerItemWorld, namespaces: tuple[str, ...]) -> AsyncIterator[Any]:
    """A client of a SQL user that `loom sql-access` granted `namespaces` of the org."""
    user = f"it_sql_items_{uuid.uuid4().hex[:8]}"
    try:
        granted = await sql_access.grant(
            user, Scope(w.org, namespaces), login_check=_login_check, ch=w.store
        )
        reader = ch_client_from_env(username=user, password=granted.password)
        try:
            yield reader
        finally:
            reader.close()
    finally:
        await sql_access.revoke(user, ch=w.store)


@pytest.mark.parametrize("namespaces", [(ENG,), ("*",)])
async def test_the_views_show_nothing_of_a_row_written_from_per_item_reads(
    writes: Writes,  # noqa: F811
    namespaces: tuple[str, ...],
) -> None:
    per_item_requests = await around_a_read(writes)
    await events.get_emitter().flush_now()
    async with _reader(writes.w, namespaces) as reader:
        assert _rows(reader, CURRENT) == [(ENG, "beside", "-"), (ENG, "office", "-")]
        assert _rows(reader, HISTORY) == [(ENG, "beside", "-", 0), (ENG, "office", "-", 0)]
        rows = _rows(reader, LEDGER)
        # Each per-item write has its row, and none carries its key. A plain write's row
        # keeps its key unless the write was served a labelled peer.
        ledger_keys = {(request, key) for request, key in rows if request in per_item_requests}
        assert ledger_keys == {(request, "") for request in per_item_requests}, rows


@pytest.mark.parametrize("namespaces", [(ENG,), ("*",)])
async def test_the_views_show_a_disclosed_row(
    disclosing: Disclosing,  # noqa: F811
    namespaces: tuple[str, ...],
) -> None:
    """x's labelled note, and x's labelled revision of a plain key, which tombstoned its
    version in `eng`, each disclosed: the note reads, and the key shows every version in
    `eng`, the deletion between its plain and its disclosed version included."""
    d, w = disclosing, disclosing.w
    await d.writes.ok("revised", "The revised note.")
    published = [await d.labelled(key, w.item_p) for key in ("labelled-note", "revised")]
    for memory_id in published:
        await d.disclose(memory_id)
    async with _reader(w, namespaces) as reader:
        assert _rows(reader, CURRENT) == [(ENG, "labelled-note", "-"), (ENG, "revised", "-")]
        assert _rows(reader, HISTORY) == [
            (ENG, "labelled-note", "-", 0),
            (ENG, "revised", "-", 0),
            (ENG, "revised", "-", 0),
            (ENG, "revised", "-", 1),
        ]
