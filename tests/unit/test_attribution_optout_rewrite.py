"""The rewrite a confirmed attribution opt-out starts, and the source governance worker's
leg that runs it again: every free meeting map of the namespace and of its mirrors that
names a listed person is stored again with their turns read as `Participant` and every
word kept, and the older versions are purged under the opt-out's cause; a held map is
left, a second run finds nothing, and an unreadable list rewrites nothing."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import attribution_optout as a
from server.knowledge.app.speaker_documents import LoadedDoc, Rewritten
from server.knowledge.domain import speaker_text
from server.knowledge.domain.attribution_optout import OptOut, entry_of
from server.knowledge.store.attribution_optout import LegState, Listed
from server.knowledge.store.document_purge import PurgeResult
from tests.unit.speaker_world import ANA, BEN, DEMO, ORG, SHIP, meeting

NS = "eng"
MIRROR = "acl-" + "1" * 24
AT = datetime(2026, 11, 3, tzinfo=UTC)
LISTED = OptOut(ORG, (entry_of(ORG, "Ana Ruiz <ana@acme.com>", actor="", at=AT),))


@dataclass
class World:
    """The stored heads by namespace, the holds, and every rewrite and purge."""

    heads: dict[str, dict[str, LoadedDoc]] = field(default_factory=dict)
    held: set[str] = field(default_factory=set)
    mirrors: list[str] = field(default_factory=lambda: [MIRROR])
    listed: OptOut | None = LISTED
    pending: bool = False
    stored: list[tuple[str, str, str]] = field(default_factory=list)  # (ns, uri, cause)
    purged: list[tuple[str, dict[str, int], str]] = field(default_factory=list)

    def put(self, ns: str, d: LoadedDoc) -> None:
        self.heads.setdefault(ns, {})[d.source_uri] = d


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def read(org: str, ns: str) -> OptOut:
        if w.listed is None:
            raise a.OptOutUnreadable("ValueError")
        return w.listed

    async def matching(org: str, ns: str, person: Any, **kw: Any) -> list[str]:
        assert kw["kind"] == "meeting" and person == LISTED.person()
        found = sorted(
            u
            for u, d in w.heads.get(ns, {}).items()
            if u > kw["after"]
            and any(
                p.email == ANA.email if not kw["name_only"] else p.name == ANA.name
                for p in d.turn_map.participants
            )
        )
        return found[: kw["limit"]]

    async def held(org: str, ns: str, uris: Any) -> dict[str, tuple[str, ...]]:
        return {u: ("hold-1",) for u in uris if u in w.held}

    async def load(org: str, ns: str, uris: Any) -> dict[str, LoadedDoc]:
        return {u: w.heads[ns][u] for u in uris}

    async def store(org: str, ns: str, d: LoadedDoc, r: Any, **kw: Any) -> Rewritten:
        assert kw["review_route"] == a.REVIEW_ROUTE
        revision = d.row.revision + 1
        w.put(ns, meeting(d.source_uri, _turns(r), r.turn_map.participants, revision=revision))
        w.stored.append((ns, d.source_uri, kw["cause"]))
        return Rewritten(True, False, revision, r.turns_removed, 0, False, pending=w.pending)

    async def purge(org: str, ns: str, below: Any, **kw: Any) -> PurgeResult:
        w.purged.append((ns, dict(below), kw["cause"]))
        return PurgeResult(done=list(below), left=[], statements=1)

    async def mirrors(org: str, namespaces: Any, *, live_only: bool) -> list[str]:
        return list(w.mirrors)

    monkeypatch.setattr(a, "read", read)
    monkeypatch.setattr(a.speaker_documents, "matching_by_hash", matching)
    monkeypatch.setattr(a.legal_holds, "held_documents", held)
    monkeypatch.setattr(a.speaker_documents, "load_current", load)
    monkeypatch.setattr(a.speaker_documents, "store_rewrite", store)
    monkeypatch.setattr(a.speaker_documents, "purge_older_versions", purge)
    monkeypatch.setattr(a, "mirrors_of", mirrors)
    return w


def _turns(r: speaker_text.Rewrite) -> list[tuple[str, str]]:
    return [
        tuple(r.text[t.char_start : t.char_end].split(": ", 1))  # type: ignore[misc]
        for t in r.turn_map.turns
    ]


def _planning(uri: str, ns: str = NS) -> LoadedDoc:
    return meeting(uri, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], (ANA, BEN), ns=ns)


async def _run(stop_in: float = 60.0) -> a.Tally:
    return await a.rewrite_namespace(
        ORG, NS, stop_at=time.monotonic() + stop_in, actor="human:admin@acme.com"
    )


async def test_every_free_map_of_the_namespace_and_its_mirror_is_rewritten(world: World) -> None:
    world.put(NS, _planning("rec://1"))
    world.put(NS, _planning("rec://2"))
    world.put(MIRROR, _planning("rec://1", ns=MIRROR))
    world.held = {"rec://2"}

    tally = await _run()

    assert (tally.rewritten, tally.held, tally.behind) == (2, 1, False)
    assert world.stored == [(NS, "rec://1", a.CAUSE), (MIRROR, "rec://1", a.CAUSE)]
    assert world.purged == [(NS, {"rec://1": 3}, a.CAUSE), (MIRROR, {"rec://1": 3}, a.CAUSE)]
    rewritten = world.heads[NS]["rec://1"]
    assert rewritten.text == f"Participant: {SHIP}\n\nBen Ode: {DEMO}"
    assert rewritten.turn_map.participants == (BEN,)
    assert world.heads[NS]["rec://2"].text.startswith("Ana Ruiz: ")


async def test_a_second_run_finds_nothing_to_rewrite(world: World) -> None:
    world.put(NS, _planning("rec://1"))
    world.mirrors = []
    await _run()
    world.stored.clear()

    tally = await _run()

    assert tally.rewritten == 0 and world.stored == []


async def test_a_rewrite_still_owed_to_clickhouse_is_not_purged_yet(world: World) -> None:
    world.put(NS, _planning("rec://1"))
    world.mirrors, world.pending = [], True

    tally = await _run()

    assert tally.rewritten == 1 and world.purged == []


async def test_an_unreadable_list_rewrites_nothing(world: World) -> None:
    world.put(NS, _planning("rec://1"))
    world.listed = None

    tally = await _run()

    assert tally.unread and world.stored == [] and world.purged == []


async def test_a_run_past_its_deadline_leaves_the_maps_for_the_next(world: World) -> None:
    world.put(NS, _planning("rec://1"))

    tally = await _run(stop_in=-1.0)

    assert tally.behind and world.stored == []


async def test_the_maps_are_read_a_page_at_a_time(world: World) -> None:
    world.mirrors = []
    for i in range(a.REWRITE_PAGE + 3):
        world.put(NS, _planning(f"rec://{i:03d}"))

    tally = await _run()

    assert tally.rewritten == a.REWRITE_PAGE + 3
    assert [len(below) for _ns, below, _c in world.purged] == [a.REWRITE_PAGE, 3]


@dataclass
class Leg:
    listed: list[Listed] = field(default_factory=list)
    states: dict[tuple[str, str], LegState] = field(default_factory=dict)
    ran: list[str] = field(default_factory=list)
    written: list[tuple[str, str]] = field(default_factory=list)
    tallies: dict[str, a.Tally] = field(default_factory=dict)


@pytest.fixture
def leg(monkeypatch: pytest.MonkeyPatch) -> Leg:
    g = Leg()

    async def listed(**_: Any) -> list[Listed]:
        return list(g.listed)

    async def states(keys: Any, **_: Any) -> dict[tuple[str, str], LegState]:
        return {k: g.states[k] for k in keys if k in g.states}

    async def rewrite(org: str, ns: str, *, stop_at: float, actor: str) -> a.Tally:
        assert actor == a.ACTOR
        g.ran.append(ns)
        return g.tallies.get(ns, a.Tally(rewritten=1))

    async def write_state(org: str, ns: str, *, digest: str, ran_at: datetime) -> None:
        g.written.append((ns, digest))

    monkeypatch.setattr(a.store, "namespaces_with_lists", listed)
    monkeypatch.setattr(a.store, "read_states", states)
    monkeypatch.setattr(a.store, "write_state", write_state)
    monkeypatch.setattr(a, "rewrite_namespace", rewrite)
    monkeypatch.setattr(a, "utc_now", lambda: AT)
    return g


async def test_the_leg_runs_a_changed_or_stale_list_and_skips_a_fresh_one(leg: Leg) -> None:
    day = timedelta(seconds=a.RERUN_SECONDS)
    leg.listed = [
        Listed(ORG, "changed", "d2"),
        Listed(ORG, "fresh", "d1"),
        Listed(ORG, "new", "d1"),
        Listed(ORG, "stale", "d1"),
    ]
    leg.states = {
        (ORG, "changed"): LegState("d1", AT),
        (ORG, "fresh"): LegState("d1", AT - day / 2),
        (ORG, "stale"): LegState("d1", AT - day),
    }
    leg.tallies["new"] = a.Tally(unread=True)

    tally = await a.optout_leg(stop_at=time.monotonic() + 60)

    assert leg.ran == ["changed", "new", "stale"]
    assert leg.written == [("changed", "d2"), ("stale", "d1")]  # an unread list runs again
    assert tally.counts() == {"optout_namespaces": 3, "optout_rewritten": 2}
    assert not tally.behind


async def test_a_namespace_left_with_maps_marks_the_pass_behind(leg: Leg) -> None:
    leg.listed = [Listed(ORG, "big", "d1"), Listed(ORG, "next", "d1")]
    leg.tallies["big"] = a.Tally(rewritten=5, behind=True)

    tally = await a.optout_leg(stop_at=time.monotonic() + 60)

    assert tally.behind and leg.ran == ["big"] and leg.written == []
