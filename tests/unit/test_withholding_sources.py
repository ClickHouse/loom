"""The native withhold's read (`copy_freshness._native`, through `withheld`): the cards set
to withhold, the registrations they must match, the clocks rows, the cache, and the
failure rules.

A defect these fail on: a registry or clocks read with no withhold card; a card of a
repository set, of a removed registration, of a mirrored source or of a worker copy
counted; a card with no clocks row served; a statement without the cache off; a failed
stamps read that hides a native document; a failed card read that hides documents a kept
answer serves, or serves them with no kept answer, or trusts a kept answer past its 600 s;
a failed clocks read that hides a `flag`, mirrored, worker or removed source's documents or
is kept; a failed registry or clocks read a strict reader cannot tell from a withheld
source, or logged as the other; a kept answer read again inside its fresh window, or never
after it; requests that miss a namespace at the same moment each sending a card read; and
the card read waiting for the stamps.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch, naming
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
        # The native sources holding an acknowledgement deadline (`store.ack_due_in`).
        self.due: list[KnowledgeSource] = []
        self.asked: dict[str, list[Any]] = {"sources": [], "clocks": []}
        self.decision: list[bool] = []
        # Whether each read of the sources due an acknowledgement was sequential.
        self.sequential: list[bool] = []
        self.ch = RecordingCH().on(CARDS, self._card_rows)
        self.clock = ManualClock(t=1000.0)
        monkeypatch.setattr(copy_freshness.time, "monotonic", self.clock.monotonic)
        monkeypatch.setattr(copy_freshness, "utc_now", lambda: NOW)
        monkeypatch.setattr(copy_freshness.store, "coverage_sources_in", self._sources_in)
        monkeypatch.setattr(copy_freshness.catalog_store, "newest_clocks_of", self._clocks_of)
        monkeypatch.setattr(copy_freshness.store, "ack_due_in", self._due_in)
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

    async def _due_in(self, org: str, namespaces: list[str], **kw: Any) -> Any:
        self.decision.append(ch.decision_reads_var.get())
        self.sequential.append(ch.sequential_reads_active())
        if "due" in self.fail:
            raise ConnectionError("store down")
        return [s for s in self.due if s.namespace in namespaces][: kw["limit"]]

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
    # The card read and the read of the sources due an acknowledgement, both decisions.
    assert world.decision == [True, True] and not ch.decision_reads_var.get()


def _due(name: str, hours: float, kind: str = "gdrive", **more: Any) -> KnowledgeSource:
    """A native source read collection-wide whose acknowledgement deadline is `hours`
    from now."""
    at = (NOW + timedelta(hours=hours)).isoformat()
    return KnowledgeSource(
        ORG,
        NS,
        name,
        kind,
        f"s-{name}",
        items=[{"type": "folder", "id": "f1"}],
        credential_mode="shared",
        ack_due_at=at,
        **more,
    )


async def test_a_native_source_past_its_acknowledgement_deadline_is_withheld(
    world: World,
) -> None:
    """Fails when a native source past the deadline of an acknowledgement it lacks, or one
    a grant widened past the count it acknowledged, serves a document, is not named to
    the reader or is counted, or when one whose deadline is ahead, or one that takes no
    acknowledgement, is withheld or the one ahead is not named as due."""
    world.due = [
        _due("drive", -1),
        _due("ahead", 24),
        _due("renew", -1, collection_wide_ack={"at": "2030-01-01T00:00:00+00:00"}),
        _due("chat", -1, kind="slack"),
    ]
    held = await world.withheld()
    assert held.tagged == {(NS, "source:drive"), (NS, "source:renew")}
    assert held.ack_sources == {(NS, "drive"), (NS, "renew")}
    assert held.hides_address(NS, "drive:doc", tags=("source:drive",))
    assert not held.hides_address(NS, "drive:doc", tags=("source:ahead",))
    assert held.due == {copy_freshness.DueSource(NS, "ahead", "ack_due", world.due[1].ack_due_at)}
    # A native withhold is counted by no statement.
    assert not held.holds_copies
    # A source due with its deadline ahead alone leaves nothing out and is still named.
    world.due = [_due("ahead", 24)]
    world.clock.advance(copy_freshness.WITHHOLD_FRESH_S + 1)
    held = await world.withheld()
    assert not held and held.due == {
        copy_freshness.DueSource(NS, "ahead", "ack_due", world.due[0].ack_due_at)
    }


async def test_a_failed_due_read_withholds_like_a_failed_card_read(world: World) -> None:
    """Fails when the read of the sources due an acknowledgement fails and a native source
    past its deadline is served, or the failure keeps an answer: with no kept answer the
    namespace's native sources are withheld; a kept answer keeps withholding its source."""
    world.due = [_due("drive", -1)]
    assert (await world.withheld()).ack_sources == {(NS, "drive")}
    world.fail.add("due")
    world.clock.advance(copy_freshness.WITHHOLD_FRESH_S + 1)
    held = await world.withheld()
    assert held.tagged == {(NS, "source:drive")} and not held.unread_native
    world.clock.advance(copy_freshness.WITHHOLD_CARDS_STALE_S)
    assert (await world.withheld()).unread_native == {NS}


async def test_a_deadline_stored_here_withholds_at_the_next_read(world: World) -> None:
    """Fails when this process serves a native source it just stored past its deadline
    (`forget_due`, after a grant's stamp) from the answer it kept, or from its last good
    answer when the next read fails; when the read after it is not sequential, so a
    replica behind the write answers from before it; when a read that fails spends that;
    or when a later read keeps paying for it."""
    world.due = [_due("drive", 24)]
    assert not await world.withheld()
    world.due = [_due("drive", -1)]
    assert not await world.withheld()
    copy_freshness.forget_due(ORG, NS)
    world.fail.add("due")
    assert (await world.withheld()).unread_native == {NS}
    world.fail.clear()
    assert (await world.withheld()).ack_sources == {(NS, "drive")}
    world.clock.advance(copy_freshness.WITHHOLD_FRESH_S)
    await world.withheld()
    assert world.sequential == [False, True, True, False]


async def test_a_read_under_way_at_a_stored_deadline_keeps_no_last_good_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read that began before `forget_due` keeps what it saw as the last good
    answer: a read that fails next would serve the source the write left past its
    deadline."""
    world.due = [_due("drive", 24)]
    read_due, seen, release = world._due_in, asyncio.Event(), asyncio.Event()

    async def held_open(org: str, namespaces: list[str], **kw: Any) -> Any:
        rows = await read_due(org, namespaces, **kw)
        seen.set()
        await release.wait()
        return rows

    monkeypatch.setattr(copy_freshness.store, "ack_due_in", held_open)
    read = asyncio.create_task(world.withheld())
    await seen.wait()
    world.due = [_due("drive", -1)]
    copy_freshness.forget_due(ORG, NS)
    release.set()
    assert not await read
    world.fail.add("due")
    assert (await world.withheld()).unread_native == {NS}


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
    assert world.decision == [True, True, True, True]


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
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """The live native card's source is withheld; a `flag` source, a mirrored source's
    card, a worker copy's card and a removed source's card are not, and their namespace
    is not read as withheld."""
    world.card("wiki", WIKI)
    world.card("shared", "s-shared", namespace=OTHER)
    world.card("agent", "s-agent", namespace=OTHER)
    world.card("old", "s-removed", namespace=OTHER)
    world.sources = [
        _source("wiki", WIKI),
        _source("notes", NOTES),
        _source("shared", "s-shared", namespace=OTHER, access=MIRRORED_ACCESS),
        KnowledgeSource(ORG, OTHER, "agent", "mcp", "s-agent"),
    ]
    world.clocks[NS, WIKI] = _clocks(age_s=10)
    world.fail.add("clocks")
    with caplog.at_level(logging.WARNING, logger=copy_freshness.__name__):
        held = await world.withheld(NS, OTHER)
    assert held.tagged == {(NS, "source:wiki")} and held.namespaces == {NS}
    assert held.unread_clocks == {NS} and not held.unread_native
    assert degradations.current() == ["knowledge: source_withhold_unread"]
    assert [r.getMessage().split(" for ")[0] for r in caplog.records] == ["withhold clocks unread"]
    # Nothing was kept of the namespace whose clocks were not read: the next request reads
    # it again and serves the source. The other namespace's answer was whole, and is kept.
    world.fail.clear()
    assert await world.withheld(NS, OTHER) == Withheld()
    (_, again) = world.ch.statements(CARDS)
    assert again.params["ns"] == [NS]


async def test_a_failed_registry_read_withholds_every_withhold_card(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """With no registration read, no card can be told apart: each one's source is
    withheld, the strict readers refuse, and the failure is logged as the registry's."""
    world.card("wiki", WIKI)
    world.card("shared", "s-shared")
    world.fail.add("sources")
    with caplog.at_level(logging.WARNING, logger=copy_freshness.__name__):
        held = await world.withheld()
    assert held.tagged == {(NS, "source:wiki"), (NS, "source:shared")}
    assert held.unread_clocks == {NS} and world.asked["clocks"] == []
    assert [r.getMessage().split(" for ")[0] for r in caplog.records] == [
        "withhold registry unread"
    ]
    assert degradations.current() == ["knowledge: source_withhold_unread"]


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
    world.clock.advance(copy_freshness.WITHHOLD_FRESH_S - 0.5)
    # The kept row is judged again at each read: the bound passed since it was read.
    monkeypatch.setattr(copy_freshness, "utc_now", lambda: NOW + timedelta(seconds=200))
    assert (await world.withheld()).tagged == {(NS, "source:wiki")}
    assert len(world.ch.statements(CARDS)) == 1
    world.clock.advance(0.5)
    await world.withheld()
    assert len(world.ch.statements(CARDS)) == 2


async def test_requests_that_miss_a_namespace_at_once_share_one_card_read(world: World) -> None:
    world.card("wiki", WIKI)
    world.sources = [_source("wiki", WIKI)]
    first, second = await asyncio.gather(world.withheld(), world.withheld())
    assert first == second and first.tagged == {(NS, "source:wiki")}
    assert len(world.ch.statements(CARDS)) == 1
    assert len(world.asked["sources"]) == len(world.asked["clocks"]) == 1


async def test_the_withhold_read_is_the_org_s_own_and_not_the_request_s(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every request of the namespace shares a withhold read, so its statements carry their
    own tag, the org's quota key and the org's tenant key, and the request keeps its own.
    Fails when the read sends no quota key or counts under the `-` tenant key: the reads of
    every org would then share the slots the tenant reserve leaves one key."""
    from server.core import tenant_pool

    seen: list[tuple[str, str, str]] = []
    due_in = copy_freshness.store.ack_due_in

    async def noted(org: str, namespaces: list[str], **kw: Any) -> Any:
        seen.append((ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()))
        return await due_in(org, namespaces, **kw)

    monkeypatch.setattr(copy_freshness.store, "ack_due_in", noted)

    async def request() -> tuple[str, str, str]:
        ch.set_query_tag("knowledge.search req-1")
        ch.set_quota_key(f"{ORG}:alice")
        await world.withheld()
        return ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()

    assert await asyncio.create_task(request()) == ("knowledge.search req-1", f"{ORG}:alice", "-")
    assert seen == [("copy_withheld_sources", f"{ORG}:", ORG)]


async def test_the_card_read_does_not_wait_for_the_stamps(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The card read holds until the stamps read has begun: a `withheld` that read one
    after the other would never end."""
    stamps_began = asyncio.Event()

    async def stamps(org: str, namespaces: Any, **_: Any) -> dict[str, tuple[Any, ...]]:
        stamps_began.set()
        return dict.fromkeys(namespaces, ())

    async def cards(org: str, namespaces: Any, **_: Any) -> list[tuple[str, str, str]]:
        await stamps_began.wait()
        return []

    monkeypatch.setattr(copy_freshness, "stamps", stamps)
    monkeypatch.setattr(copy_freshness.catalog_store, "withholding_cards", cards)
    assert await asyncio.wait_for(world.withheld(), timeout=5) == Withheld()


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
    assert await world.withheld("acl-" + "a" * 24, naming.shadow_of(NS)) == Withheld()
    assert not world.ch.calls
