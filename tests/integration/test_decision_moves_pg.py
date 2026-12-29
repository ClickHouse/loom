"""A widening under the Postgres authority: the moved decision's memory head and record
head are the authority's in the collection, under the memory id and record id they had
in the store, the store keeps neither, and ClickHouse's copies agree.

Documents, mining and reads run in-process with the fleet gates open, in the
`integration-postgres` job, whose server and this process share the authority. Skips
under the ClickHouse authority.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core import pg
from server.memory.app import decision_moves
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _decision_moves as dm
from tests.integration import _lineage as lineage
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org under the Postgres authority, with this process's client connected,
    the fake model chosen on purpose and every live server past the lineage and scope
    marks."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    dm.open_gates(monkeypatch)
    pg.enabled() or pytest.skip("needs the Postgres authority")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("dcmovepg")


async def _record_ids(org: str, namespace: str, key: str) -> set[str]:
    """The record heads the authority holds for the key in `namespace`."""
    rows = await pg.fetch(
        "SELECT record_id::text AS rid FROM loom.records WHERE org = $1 AND namespace = $2"
        " AND schema_name = $3 AND memory_key = $4",
        org,
        namespace,
        SCHEMA_NAME,
        key,
    )
    return {str(r["rid"]) for r in rows}


async def test_a_moved_decision_keeps_its_ids_in_the_authority(org: str) -> None:
    from server.memory.store import pg_memory

    w = await dm.world(org)
    rids = await _record_ids(org, dm.STORE, w.kept)
    assert rids

    out = await decision_moves.widen(
        org,
        mirror=dm.STORE,
        collection=dm.COLLECTION,
        source_name=dm.SOURCE,
        source_id=dm.SOURCE_ID,
        in_transit=False,
    )
    assert (out.retired, out.moved, out.left) == ([w.unreviewed], [w.kept], {})

    there = (org, dm.COLLECTION, EXTRACTOR_AGENT, "-", "-", w.kept)
    here = (org, dm.STORE, EXTRACTOR_AGENT, "-", "-", w.kept)
    heads = await pg_memory.heads_by_keys([there, here], include_tombstoned=True)
    assert set(heads) == {there}
    assert str(heads[there]["memory_id"]) == w.ids[w.kept]
    assert await _record_ids(org, dm.COLLECTION, w.kept) == rids
    assert await _record_ids(org, dm.STORE, w.kept) == set()

    async def agreed() -> bool | None:
        rows = await lineage.rows(org, dm.COLLECTION)
        recs = await dm.records(org, dm.COLLECTION, w.kept)
        same = set(rows) == {w.kept} and rows[w.kept]["memory_id"] == w.ids[w.kept]
        return True if same and set(recs) == rids else None

    assert await eventually(agreed, max_wait=30, description="ClickHouse to hold the move")
    assert w.kept not in await lineage.rows(org, dm.STORE)
