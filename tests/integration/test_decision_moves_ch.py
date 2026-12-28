"""A widening on the real schema: the unreviewed decision mined from the source's documents
retires in its store, the one a person pinned moves into the collection with its memory
id, key, versions and records, its record's scope fields emptied, and leaves the store;
a decision of another source stays. A repeat after the copies and before the purge
copies nothing twice and finishes the move.

A defect these fail on: a moved decision under a new id or key, a version or record left
behind or written twice, a record that keeps its scope, an id that no longer answers, a
retired decision still served, or a decision of another source moved or retired.
Documents, mining and reads run in-process with the fleet gates open. Skips without
LOOM_CH_HOST.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core.ch import get_client
from server.memory.app import decision_moves
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _decision_moves as dm
from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected, the fake model chosen on
    purpose and every live server past the lineage and scope marks."""
    from server.settings import Settings, settings

    dm.open_gates(monkeypatch)
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("dcmove")


async def _widen(org: str) -> decision_moves.Widened:
    return await decision_moves.widen(
        org, mirror=dm.STORE, collection=dm.COLLECTION, source_name=dm.SOURCE
    )


async def _record_rows(org: str, namespace: str, key: str) -> dict[str, int]:
    """record id -> the rows ClickHouse holds of it, every version."""
    got = await get_client().query_all(
        "SELECT toString(record_id) AS rid, count() AS n FROM loom.memory_records"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
        " GROUP BY rid SETTINGS select_sequential_consistency = 1",
        {"org": org, "ns": namespace, "key": key},
    )
    return {str(r["rid"]): int(r["n"]) for r in got}


async def test_a_widening_retires_the_unreviewed_and_moves_the_pinned_with_its_id(
    org: str,
) -> None:
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app.handlers import handle_memory_get_by_id

    w = await dm.world(org)
    assert await decision_moves.dry_run(org, dm.STORE, dm.SOURCE) == decision_moves.MoveCounts(
        move=1, retire=1
    )
    versions = await dm.versions(org, dm.STORE, w.kept)
    records = await dm.records(org, dm.STORE, w.kept)
    assert len(versions) >= 2 and records  # the mined version and the pin

    out = await _widen(org)
    assert (out.retired, out.moved, out.left) == ([w.unreviewed], [w.kept], {})

    # The collection holds the pinned decision under its id and key, every version and
    # record, the record's scope fields emptied and the rest as it was.
    held = await lineage.rows(org, dm.COLLECTION)
    assert set(held) == {w.kept}
    assert held[w.kept]["memory_id"] == w.ids[w.kept] and held[w.kept]["pinned"]
    assert await dm.versions(org, dm.COLLECTION, w.kept) == versions
    moved = await dm.records(org, dm.COLLECTION, w.kept)
    assert set(moved) == set(records)
    for rid, rec in moved.items():
        assert (rec["record"]["scope"], rec["record"]["origin_item"]) == ("", "")
        before = {
            k: x for k, x in records[rid]["record"].items() if k not in decision_moves.WIDENED
        }
        after = {k: x for k, x in rec["record"].items() if k not in decision_moves.WIDENED}
        assert (after, rec["state"]) == (before, records[rid]["state"])
    got = await handle_memory_get_by_id(MemoryGetByIdInput(org=org, memory_id=w.ids[w.kept]))
    assert got.found and (got.namespace, got.memory_key) == (dm.COLLECTION, w.kept)

    # The store keeps no row of it; the unreviewed one is withdrawn there, its edges
    # dropped, and the other source's decision stays live.
    left = await lineage.rows(org, dm.STORE)
    assert set(left) == {w.unreviewed, w.other}
    assert left[w.unreviewed]["tombstoned_at"] is not None
    assert left[w.other]["tombstoned_at"] is None
    edges = await lineage.edges(org, memory_key=w.kept)
    assert {(e["namespace"], e["state"]) for e in edges} == {
        (dm.COLLECTION, "live"),
        (dm.STORE, "deleted"),
    }
    (gone,) = [e for e in edges if e["namespace"] == dm.STORE]
    assert gone["cause"] == "moved"
    (live,) = [e for e in edges if e["namespace"] == dm.COLLECTION]
    assert (live["memory_id"], live["doc_namespace"], live["source_name"]) == (
        w.ids[w.kept],
        dm.STORE,
        dm.SOURCE,
    )
    assert "live" not in {e["state"] for e in await lineage.edges(org, memory_key=w.unreviewed)}
    assert {e["state"] for e in await lineage.edges(org, memory_key=w.other)} == {"live"}
    assert await decision_moves.dry_run(org, dm.STORE, dm.SOURCE) == decision_moves.MoveCounts()


async def test_a_repeat_after_the_copies_finishes_the_move_and_copies_nothing_twice(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await dm.world(org)
    versions = await dm.versions(org, dm.STORE, w.kept)
    purge = decision_moves._purge

    async def unconfirmed(*_args: Any) -> set[str]:
        return set()

    monkeypatch.setattr(decision_moves, "_purge", unconfirmed)
    out = await _widen(org)
    assert (out.retired, out.moved, out.left) == ([w.unreviewed], [], {w.kept: "purging"})
    assert set(await lineage.rows(org, dm.COLLECTION)) == {w.kept}
    assert w.kept in await lineage.rows(org, dm.STORE)
    copied = await _record_rows(org, dm.COLLECTION, w.kept)

    monkeypatch.setattr(decision_moves, "_purge", purge)
    again = await _widen(org)
    assert (again.retired, again.moved, again.left) == ([], [w.kept], {})
    assert await dm.versions(org, dm.COLLECTION, w.kept, final=False) == versions
    assert await _record_rows(org, dm.COLLECTION, w.kept) == copied
    assert set(copied.values()) == {1}
    assert w.kept not in await lineage.rows(org, dm.STORE)
    ident = (org, dm.COLLECTION, EXTRACTOR_AGENT, "-", "-", w.kept)
    from server.memory.store import memory_rows_by_identity_keys

    head = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    assert str(head.memory_id) == w.ids[w.kept]
