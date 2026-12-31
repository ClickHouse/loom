"""A widening on the real schema: the unreviewed decision mined from the source's documents
retires in its store, the one a person pinned moves into the collection with its memory
id, key, versions and records, its record's scope fields emptied, and leaves the store;
a decision of another source stays. A moved decision reads its review records, History
and search as it did, and two decisions moved into the collection stay two rows beside
the collection's own decision of the same category and scenario. A repeat after the
copies and before the purge copies nothing twice and finishes the move.

A defect these fail on: a moved decision under a new id or key, a version, record or
review record left behind or written twice, a version that loses its stored trace, a
record that keeps its scope, an id that no longer answers, a moved decision that search
no longer finds, two moved decisions folded into one or into the collection's own, a
retired decision still served, or a decision of another source moved or retired. Documents, mining and reads run in-process with the fleet gates open. Skips
without LOOM_CH_HOST.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core.ch import get_client
from server.memory.app import decision_moves
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _decision_moves as dm
from tests.integration import _lineage as lineage
from tests.integration._eventually import eventually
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
        org,
        mirror=dm.STORE,
        collection=dm.COLLECTION,
        source_name=dm.SOURCE,
        source_id=dm.SOURCE_ID,
        in_transit=False,
    )


async def _dry_run(org: str) -> decision_moves.MoveCounts:
    return await decision_moves.dry_run(org, dm.STORE, dm.SOURCE, source_id=dm.SOURCE_ID)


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
    assert await _dry_run(org) == decision_moves.MoveCounts(move=1, retire=1)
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
    assert await _dry_run(org) == decision_moves.MoveCounts()


async def test_a_repeat_after_the_copies_finishes_the_move_and_copies_nothing_twice(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await dm.world(org)
    versions = await dm.versions(org, dm.STORE, w.kept)
    purge = decision_moves._purge

    async def unconfirmed(*_args: Any, **_kw: Any) -> tuple[set[str], set[str]]:
        return set(), set()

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


async def _history(org: str, namespace: str, key: str) -> Any:
    from server.memory.api.models_temporal import MemoryHistoryInput
    from server.memory.app.curation import handle_memory_history

    return await handle_memory_history(
        MemoryHistoryInput(org=org, namespace=namespace, agent=EXTRACTOR_AGENT, memory_key=key)
    )


async def test_a_moved_decision_reads_its_reviews_history_and_search_as_before(
    org: str,
) -> None:
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.api.models_decision import DecisionReviewInput
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.decision_review import handle_decision_review
    from server.memory.app.handlers import handle_memory_get_by_id
    from server.memory.app.search.handler import handle_memory_search

    w = await dm.world(org)
    memory_id = w.ids[w.kept]

    async def read() -> Any:
        got = MemoryGetByIdInput(org=org, memory_id=memory_id, include_reviews=True)
        return await handle_memory_get_by_id(got)

    def review(action: str, **body: Any) -> DecisionReviewInput:
        return DecisionReviewInput(
            org=org, namespace=dm.STORE, memory_id=memory_id, action=action, **body
        )

    held = await read()
    with lineage.as_person(org, [dm.STORE], lineage.ANA):
        await handle_decision_review(review("confirm", if_match_sha256=held.content_sha256))
        await handle_decision_review(review("withdraw"))
    withdrawn = await read()
    assert [r.action for r in withdrawn.reviews][-2:] == ["confirm", "withdraw"]
    history = await _history(org, dm.STORE, w.kept)

    out = await _widen(org)
    assert (out.moved, out.left) == ([w.kept], {})

    # The review records, the History of memory and decision versions and the search
    # documents moved with it.
    moved = await read()
    assert (moved.namespace, moved.memory_key) == (dm.COLLECTION, w.kept)
    assert [r.model_dump() for r in moved.reviews] == [r.model_dump() for r in withdrawn.reviews]
    assert moved.confirmation == withdrawn.confirmation
    after = await _history(org, dm.COLLECTION, w.kept)
    assert [(r.version, r.source_trace) for r in after.rows] == [
        (r.version, r.source_trace) for r in history.rows
    ]
    assert [x.version_id for x in after.decision_versions] == [
        x.version_id for x in history.decision_versions
    ]

    async def found() -> bool:
        query = MemorySearchInput(
            org=org, namespace=dm.COLLECTION, query="settle the retries plan", auto_touch=False
        )
        return w.kept in {h.memory_key for h in (await handle_memory_search(query)).results}

    assert await eventually(found, max_wait=30, description="search to find the moved decision")


async def test_two_decisions_moved_into_the_collection_stay_two_rows(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import mirrors

    w = await dm.world(org)
    await lineage.pin(org, dm.STORE, w.unreviewed)
    # A decision of the collection itself with the category and scenario of `kept`,
    # recorded while the store is a mirror of the collection, takes a key of its own.
    every_mirror = mirrors.every_mirror

    async def mirrors_of(org_: str, namespace: str) -> list[str]:
        return [dm.STORE] if namespace == dm.COLLECTION else await every_mirror(org_, namespace)

    with monkeypatch.context() as patched:
        patched.setattr(mirrors, "every_mirror", mirrors_of)
        own = await lineage.record_as_extractor(
            org,
            dm.COLLECTION,
            f"knowledge:{dm.COLLECTION}/plans.md#retries",
            "retries",
            "We settle the retries plan.",
        )
    assert own != w.kept

    out = await _widen(org)
    assert (out.retired, sorted(out.moved), out.left) == ([], sorted([w.kept, w.unreviewed]), {})
    held = await lineage.rows(org, dm.COLLECTION)
    assert set(held) == {w.kept, w.unreviewed, own}
    moved = (w.kept, w.unreviewed)
    assert {k: held[k]["memory_id"] for k in moved} == {k: w.ids[k] for k in moved}
    assert held[own]["memory_id"] not in w.ids.values()
