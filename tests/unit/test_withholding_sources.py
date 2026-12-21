"""The native withhold's read (`copy_freshness._native`, through `withheld`): the cards set
to withhold, the registrations they must match, the clocks rows, the cache, and the
failure rules.

A defect these fail on: a registry or clocks read with no withhold card; a card of a
repository set, of a removed registration, of a mirrored source or of a worker copy
counted; a card with no clocks row served; a statement without the cache off; a failed
stamps read that hides a native document; a failed card read that hides documents a kept
answer serves, or serves them with no kept answer, or trusts a kept answer past its 600 s;
a failed clocks read that hides a `flag` source's documents or is kept; and a kept answer
read again inside its fresh window, or never after it.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch
from server.knowledge.app import catalog_stats, copy_freshness
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.domain import modes
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.observability import degradations
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.clock_fake import ManualClock

pytestmark = pytest.mark.withhold_cards

ORG, NS, OTHER = "acme", "team", "ops"
NOW = datetime(2030, 5, 1, 12, 0, tzinfo=UTC)
CARDS = "FROM loom.knowledge_source_cards"
WIKI, NOTES = "s-wiki", "s-notes"


def _source(name: str, source_id: str, namespace: str = NS, **more: Any) -> KnowledgeSource:
    return KnowledgeSource(ORG, namespace, name, "recording", source_id, **more)


def _clocks(age_s: float, bound_s: int = 7_200) -> tuple[datetime, str]:
    """A clocks row written now, as the refresh writes it, whose deletion time is `age_s`
    old."""
    other = modes.Clock(None, 3_600, "not_applicable")
    deletion = modes.Clock(NOW - timedelta(seconds=age_s), bound_s, "current")
    clocks = modes.Clocks(other, other, other, deletion)
    body = catalog_stats.clocks_body(clocks, incident_at=None, items=None, counts=None)
    return NOW, json.dumps(body)


class World:
    """The cards, registrations and clocks rows the read answers from, each read counted,
    and a switch that fails each."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.cards: list[dict[str, str]] = []
        self.sources: list[KnowledgeSource] = []
        self.clocks: dict[tuple[str, str], tuple[datetime, str]] = {}
        self.fail: set[str] = set()
        self.asked: dict[str, list[Any]] = {"sources": [], "clocks": []}
        self.decision: list[bool] = []
        self.ch = RecordingCH().on(CARDS, self._card_rows)
        self.clock = ManualClock(t=1000.0)
        monkeypatch.setattr(copy_freshness.time, "monotonic", self.clock.monotonic)
        monkeypatch.setattr(copy_freshness, "utc_now", lambda: NOW)
        monkeypatch.setattr(copy_freshness.store, "coverage_sources_in", self._sources_in)
        monkeypatch.setattr(copy_freshness.catalog_store, "newest_clocks_of", self._clocks_of)
        degradations.begin()

    def card(self, name: str, source_id: str, namespace: str = NS) -> None:
        self.cards.append({"namespace": namespace, "card_key": name, "source_id": source_id})

    def _card_rows(self, _sql: str, params: dict[str, Any]) -> list[dict[str, str]]:
        self.decision.append(ch.decision_reads_var.get())
        if "cards" in self.fail:
            raise ConnectionError("store down")
        return [c for c in self.cards if c["namespace"] in params["ns"]][: params["limit"]]

    async def _sources_in(self, org: str, namespaces: list[str], **kw: Any) -> Any:
        self.decision.append(ch.decision_reads_var.get())
        self.asked["sources"].append(list(namespaces))
        if "sources" in self.fail:
            raise ConnectionError("store down")
        return [s for s in self.sources if s.namespace in namespaces]

    async def _clocks_of(self, org: str, namespaces: Any, source_ids: Any, **kw: Any) -> Any:
        self.decision.append(ch.decision_reads_var.get())
        self.asked["clocks"].append((list(namespaces), list(source_ids)))
        if "clocks" in self.fail:
            raise ConnectionError("store down")
        return {k: v for k, v in self.clocks.items() if k[0] in namespaces and k[1] in source_ids}

    async def withheld(self, *namespaces: str) -> Withheld:
        return await copy_freshness.withheld(ORG, list(namespaces or (NS,)), ch=self.ch)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


async def test_with_no_withhold_card_only_the_card_read_runs(world: World) -> None:
    world.sources = [_source("wiki", WIKI)]
    held = await world.withheld()
    assert not held and held == Withheld()
    (card,) = world.ch.statements(CARDS)
    assert card.params["ns"] == [NS] and card.params["flag"] == "flag"
    assert "{org:String}" in card.sql and "'flag'" not in card.sql
    assert world.asked == {"sources": [], "clocks": []}
    assert world.decision == [True] and not ch.decision_reads_var.get()


async def test_a_withhold_card_past_its_bound_withholds_its_sources_documents(
    world: World,
) -> None:
    world.card("wiki", WIKI)
    world.sources = [_source("wiki", WIKI), _source("notes", NOTES)]
    world.clocks[NS, WIKI] = _clocks(age_s=7_300)
    world.clocks[NS, NOTES] = _clocks(age_s=7_300)
    held = await world.withheld()
    assert held.tagged == {(NS, "source:wiki")} and held.namespaces == {NS}
    assert held.org == ORG and not held.unread_native and not held.holds_copies
    # The clocks read asks only the card's namespace and source id.
    assert world.asked["clocks"] == [([NS], [WIKI])]
    assert world.decision == [True, True, True]


async def test_a_withhold_card_within_its_bound_is_served(world: World) -> None:
    world.card("wiki", WIKI)
    world.sources = [_source("wiki", WIKI)]
    world.clocks[NS, WIKI] = _clocks(age_s=1_900)
    assert await world.withheld() == Withheld()


async def test_a_withhold_card_with_no_clocks_row_is_withheld(world: World) -> None:
    world.card("wiki", WIKI)
    world.sources = [_source("wiki", WIKI)]
    assert (await world.withheld()).tagged == {(NS, "source:wiki")}


async def test_a_card_of_no_live_native_registration_counts_for_nothing(world: World) -> None:
    """A card a removed source left (its id is not the active registration's), and the
    card of a mirrored source or of a worker copy, which withhold by their own rule."""
    world.card("wiki", "s-removed")
    world.card("shared", "s-shared")
    world.card("agent", "s-agent")
    world.sources = [
        _source("wiki", WIKI),
        _source("shared", "s-shared", access=MIRRORED_ACCESS),
        KnowledgeSource(ORG, NS, "agent", "mcp", "s-agent"),
    ]
    held = await world.withheld()
    assert not held and held.namespaces == frozenset()
    assert world.asked["clocks"] == []


async def test_a_failed_stamps_read_leaves_the_native_withhold_as_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("store down")

    monkeypatch.setattr(copy_freshness, "stamps", refused)
    held = await world.withheld()
    assert held.unread == {NS} and not held.tagged and not held.unread_native
    assert "loom.documents" not in held.sql({})


async def test_a_failed_card_read_serves_the_kept_answer_for_600_s(world: World) -> None:
    world.card("wiki", WIKI, namespace=OTHER)
    world.sources = [_source("wiki", WIKI, namespace=OTHER)]
    assert await world.withheld(NS, OTHER) == Withheld(
        org=ORG, tagged=frozenset({(OTHER, "source:wiki")})
    )
    world.fail.add("cards")
    world.clock.advance(copy_freshness.WITHHOLD_FRESH_S + 1)
    # A kept answer with no card hides nothing; one with a card keeps hiding its source.
    held = await world.withheld(NS, OTHER)
    assert held.tagged == {(OTHER, "source:wiki")} and not held.unread_native
    assert degradations.current() == ["knowledge: source_withhold_unread"]

    world.clock.advance(copy_freshness.WITHHOLD_CARDS_STALE_S - copy_freshness.WITHHOLD_FRESH_S)
    held = await world.withheld(NS, OTHER)
    assert held.unread_native == {NS, OTHER} and not held.tagged
    assert held.sql({}).startswith("NOT (namespace, source_uri) IN (SELECT")


async def test_a_failed_card_read_with_no_kept_answer_hides_that_namespace_alone(
    world: World,
) -> None:
    assert await world.withheld(NS) == Withheld()
    world.fail.add("cards")
    held = await world.withheld(NS, OTHER)
    assert held.unread_native == {OTHER} and held.namespaces == {OTHER}


async def test_a_failed_clocks_read_withholds_only_the_withhold_cards_and_keeps_nothing(
    world: World,
) -> None:
    world.card("wiki", WIKI)
    world.sources = [_source("wiki", WIKI), _source("notes", NOTES)]
    world.clocks[NS, WIKI] = _clocks(age_s=10)
    world.fail.add("clocks")
    held = await world.withheld()
    assert held.tagged == {(NS, "source:wiki")} and not held.unread_native
    assert degradations.current() == ["knowledge: source_withhold_unread"]
    # Nothing was kept: the next request reads again and serves the source.
    world.fail.clear()
    assert await world.withheld() == Withheld()
    assert len(world.ch.statements(CARDS)) == 2


async def test_a_failed_registry_read_withholds_the_withhold_cards(world: World) -> None:
    world.card("wiki", WIKI)
    world.fail.add("sources")
    assert (await world.withheld()).tagged == {(NS, "source:wiki")}


async def test_more_cards_than_one_read_returns_fail_as_a_card_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(copy_freshness, "STAMP_READ_ROWS", 1)
    world.card("wiki", WIKI)
    world.card("notes", NOTES)
    assert (await world.withheld()).unread_native == {NS}


async def test_a_kept_answer_is_read_again_after_its_fresh_window(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.card("wiki", WIKI)
    world.sources = [_source("wiki", WIKI)]
    world.clocks[NS, WIKI] = _clocks(age_s=7_100)
    assert await world.withheld() == Withheld()
    world.clock.advance(copy_freshness.WITHHOLD_FRESH_S)
    # The kept row is judged again at each read: the bound passed since it was read.
    monkeypatch.setattr(copy_freshness, "utc_now", lambda: NOW + timedelta(seconds=200))
    assert (await world.withheld()).tagged == {(NS, "source:wiki")}
    assert len(world.ch.statements(CARDS)) == 1
    world.clock.advance(0.5)
    await world.withheld()
    assert len(world.ch.statements(CARDS)) == 2


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")
async def test_the_card_read_takes_no_repository_set_and_no_flag_card(tmp_path: Path) -> None:
    """The card statement as ClickHouse runs it: a repository set's card (keyed
    `repo:<repository>`, with no source id) and a `flag` card are not returned, nor a card
    of a namespace not asked."""
    local = KeptCH(tmp_path, ddl("knowledge_source_cards"))
    for namespace, key, source_id, action in (
        (NS, "wiki", WIKI, "withhold"),
        (NS, "repo:handbook", "", "withhold"),
        (NS, "notes", NOTES, "flag"),
        ("elsewhere", "wiki", WIKI, "withhold"),
    ):
        await local.execute(
            "INSERT INTO loom.knowledge_source_cards"
            " (org, namespace, card_key, source_id, deletion_lag_action, version)"
            " VALUES ({org:String}, {ns:String}, {key:String}, {id:String}, {action:String}, 1)",
            {"org": ORG, "ns": namespace, "key": key, "id": source_id, "action": action},
        )
    found = await catalog_store.withholding_cards(ORG, [NS, OTHER], limit=10, ch=local)
    assert found == [(NS, "wiki", WIKI)]


async def test_a_reserved_name_is_answered_without_a_read(world: World) -> None:
    assert await world.withheld("acl-" + "a" * 24) == Withheld()
    assert not world.ch.calls
