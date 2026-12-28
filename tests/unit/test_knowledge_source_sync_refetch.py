"""A stored copy a narrowed strip rule left without text, fetched again by the sync: the
listing marks it (`source_sync.mark_refetch`), and the item is fetched at its stored
revision through the kind's client, as one unit of the turn's document bound and one
grant of the upstream budget. A defect these fail on: a marked copy skipped as unchanged,
a refetch that costs no unit of the turn's bound or draws nothing from the budget, and a
refetch the budget denies that drops the copy's mark instead of fetching it next pass,
and a marked copy any kind's turn reads as unchanged."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any

import pytest

from server.core.upstream_budget import BudgetKey
from server.knowledge.app import source_sync
from server.settings import settings
from tests.unit.test_knowledge_source_sync import DOCS, ORG, REV1, _file, _stored, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

KEY = BudgetKey(ORG, "source:id-decks", "gdrive", "default")
STORED = "# Design\n\nWe chose."  # what an earlier strip left of the export


def _exports(world: _World) -> list[str]:
    return [r.url.path for r in world.requests if r.url.path.endswith("/export")]


def _marking(world: _World, monkeypatch: pytest.MonkeyPatch, then: Any = None) -> list[int]:
    """Each listed copy not yet written again marked for a fetch, as `mark_refetch`
    marks one a narrowed rule stripped; `then()` runs after each marking. Answers each
    pass's count of marked copies."""
    passes: list[int] = []

    async def marking(src: Any, copies: list[dict[str, str]]) -> None:
        written = {inp.source_uri for inp, _ in world.upserts}
        marked = [c for c in copies if c["source_uri"] not in written]
        for c in marked:
            c["boilerplate_refetch"] = "1"
        passes.append(len(marked))
        if then is not None:
            then()

    monkeypatch.setattr(source_sync, "mark_refetch", marking)
    return passes


def test_a_marked_copy_costs_one_of_the_turn_bound_and_one_grant(
    world: _World, upstream_budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file("doc1", DOCS, REV1), _file("doc2", DOCS, REV1)]
    uris = [_stored(world, f"doc{i}", DOCS, STORED) for i in (1, 2)]
    asyncio.run(source_sync.run_sync(full=True))
    quiet = upstream_budgets.grants(KEY)  # a pass that fetches nothing: its listing
    assert world.upserts == [] and _exports(world) == []
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 1)
    _marking(world, monkeypatch)
    asyncio.run(source_sync.run_sync(full=True))
    # one fetch at the stored revision, the bound's one unit; one grant past the listing
    assert _exports(world) == ["/drive/v3/files/doc1/export"]
    assert [inp.source_uri for inp, _ in world.upserts] == [uris[0]]
    assert upstream_budgets.grants(KEY) == 2 * quiet + 1
    asyncio.run(source_sync.run_sync(full=True))
    assert [inp.source_uri for inp, _ in world.upserts] == uris


def test_a_marked_copy_is_never_unchanged_at_its_revision() -> None:
    """The one unchanged test of every kind's turn (`sync_item`, a crawl turn's check
    before any Drive grant, a chat thread's before its name lookup)."""
    uri = "https://docs.example.com/doc1"
    prior = {"source_revision": REV1, "source_uri": uri}
    assert source_sync.unchanged_copy(prior, REV1, uri)
    assert not source_sync.unchanged_copy({**prior, "boilerplate_refetch": "1"}, REV1, uri)
    assert not source_sync.unchanged_copy(prior, REV1, uri, refetch=True)
    assert not source_sync.unchanged_copy(prior, "2026-02-01T00:00:00.000Z", uri)
    assert not source_sync.unchanged_copy(None, REV1, uri)


def test_a_copy_not_marked_is_not_fetched(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.files = [_file("doc1", DOCS, REV1)]
    _stored(world, "doc1", DOCS, STORED)

    async def unmarked(src: Any, copies: list[dict[str, str]]) -> None:
        return None

    monkeypatch.setattr(source_sync, "mark_refetch", unmarked)
    asyncio.run(source_sync.run_sync(full=True))
    assert _exports(world) == [] and world.upserts == []


def test_a_refetch_the_budget_denies_stays_marked_for_the_next_pass(
    world: _World, upstream_budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file("doc1", DOCS, REV1)]
    uri = _stored(world, "doc1", DOCS, STORED)
    pause = {"on": True}

    def paused() -> None:
        """The budget pauses once the listing is read: the fetch's draw is denied."""
        if pause["on"]:
            state = upstream_budgets.state(KEY)
            upstream_budgets.rows[KEY] = replace(state, paused_until=upstream_budgets.now + 120)

    marked = _marking(world, monkeypatch, paused)
    asyncio.run(source_sync.run_sync(full=True))
    assert _exports(world) == [] and world.upserts == []
    assert json.loads(world.states["decks"]["detail"])["status"] == "rate_limited"
    pause["on"] = False
    upstream_budgets.advance(121)
    asyncio.run(source_sync.run_sync(full=True))
    assert marked == [1, 1]  # the copy was marked again, from its stored metadata
    assert _exports(world) == ["/drive/v3/files/doc1/export"]
    assert [inp.source_uri for inp, _ in world.upserts] == [uri]
