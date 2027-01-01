"""`speaker_decisions`: a decision quotes the person when a quote is their turn in the map of
the revision its edge cites, `cited_revisions` names the revisions a speaker erasure reads
those maps at, `find_decisions` judges the edges its caller read already, and an erasure's
judge finds a decision a labelled write stored in the derived shadow.

A defect these fail on: a quote judged against the person's turns at another revision than
the one it was said in (a turn number names another turn there), a revision read from an
edge that no longer serves its decision, the edges of a page read twice, or an erasure
that reads a decision's row under the namespace's name alone.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core.naming import shadow_of
from server.erasure.app import speaker_saga
from server.erasure.domain.speaker_match import DocMatch
from server.memory.app import decision_cascade, speaker_decisions
from server.memory.domain.decision_verdicts import PersonWords
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge
from server.memory.store import MemoryRow, decision_sources
from tests.unit import speaker_world as sw

PLANNING = "zoom://acme/meetings/planning"
STANDUP = "zoom://acme/meetings/standup"


def _edge(revision: int, turn: int, *, uri: str = PLANNING, state: str = "live") -> LineageEdge:
    edge = sw.mined_edge(sw.decision("k1", uri), sw.NS, uri, revision, turn)
    return dataclasses.replace(edge, state=state)


def test_a_quote_is_the_persons_turn_only_in_the_map_of_the_revision_its_edge_cites() -> None:
    edge = _edge(2, 1)
    assert speaker_decisions._turn_quotes([edge], {}, {(PLANNING, 2): frozenset({1})})
    # Turn 1 of another revision is another turn, and the person's turn 2 is not quoted.
    assert not speaker_decisions._turn_quotes([edge], {}, {(PLANNING, 3): frozenset({1})})
    assert not speaker_decisions._turn_quotes([edge], {}, {(PLANNING, 2): frozenset({2})})
    assert not speaker_decisions._turn_quotes([edge], {}, {(STANDUP, 2): frozenset({1})})


# Fails when the judge of a decision needs a run of the person's words or a label at the
# head: a document the person reaches only through a version below its head enters the
# judge with no run and no label there, and the decision quoting their turn in the cited
# map must still be found, the one quoting another's turn there not.
def test_a_document_reached_only_below_its_head_is_judged_by_the_cited_turns() -> None:
    row = MemoryRow(
        memory_id="m-k1",
        org=sw.ORG,
        namespace=sw.NS,
        agent="loom-decisions",
        user_id="-",
        session_id="-",
        memory_key="k1",
        memory_type="semantic",
        value="ship on Friday",
        confidence=0.8,
        version=1,
        pinned=False,
        created_at=datetime(2026, 1, 5),
        expires_at=None,
        entities=[],
    )
    versions = [sw.version("r1", "ship on Friday", current=True)]
    words = PersonWords(
        sw.NS,
        {PLANNING: set()},
        {STANDUP: frozenset({"ana ruiz"})},
        {(PLANNING, 2): frozenset({1})},
    )
    rest = (versions, words, sw.run_of(sw.stored(sw.request())).person.needles)
    hers, his = _edge(2, 1), _edge(2, 3)
    [found] = speaker_decisions._judged(hers.key, row, [hers], None, *rest)
    assert found.quoting and not found.naming and found.source_uri == PLANNING
    assert speaker_decisions._judged(his.key, row, [his], None, *rest) == []


async def test_served_edges_drop_an_edge_that_no_longer_serves_its_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, list[str]]] = []
    edges = [
        _edge(2, 1),
        _edge(1, 1, state="kept"),  # its document gone, the decision still served
        _edge(5, 1, state="retired"),
        _edge(6, 1, state="deleted"),
        _edge(4, 2, uri=STANDUP),
    ]

    async def edges_of_documents(
        org: str, doc_namespace: str, uris: Sequence[str], **kw: Any
    ) -> list[LineageEdge]:
        asked.append((doc_namespace, list(uris)))
        return edges

    monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
    found = await speaker_decisions.served_edges(sw.ORG, sw.NS, [STANDUP, PLANNING, STANDUP])
    assert found == [edges[0], edges[1], edges[4]]
    assert asked == [(sw.NS, [PLANNING, STANDUP])]
    assert await speaker_decisions.served_edges(sw.ORG, sw.NS, []) == []
    assert len(asked) == 1


def test_cited_revisions_name_each_known_revision() -> None:
    edges = [_edge(2, 1), _edge(3, 4), _edge(1, 1, state="kept"), _edge(0, 1)]
    edges.append(_edge(4, 2, uri=STANDUP))
    assert speaker_decisions.cited_revisions(edges) == {PLANNING: {1, 2, 3}, STANDUP: {4}}


# Fails when `find_decisions` reads the edges again though the caller passed the read it
# made, or judges an edge of a document the person has no turn, label or word in.
async def test_find_decisions_judges_the_given_edges_of_its_documents_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []

    async def edges_of_documents(*a: Any, **kw: Any) -> list[LineageEdge]:
        asked.append(a)
        return []

    async def rows(org: str, keys: Any, **kw: Any) -> dict[Any, Any]:
        asked.append(sorted(keys))
        return {}

    monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
    monkeypatch.setattr(speaker_decisions, "_rows", rows)
    planning = _edge(2, 1)
    standup = sw.mined_edge(sw.decision("k2", STANDUP), sw.NS, STANDUP, 2, 1)
    found = await speaker_decisions.find_decisions(
        sw.ORG,
        sw.NS,
        {PLANNING: set()},
        person_labels={},
        person_turn_ids={(PLANNING, 2): frozenset({1})},
        needles=sw.run_of(sw.stored(sw.request())).person.needles,
        edges=[planning, standup],
    )
    assert found == []
    assert asked == [[planning.key]]


def _stored_row(namespace: str, **over: Any) -> MemoryRow:
    """The extractor's decision `k1` as stored under `namespace`."""
    base: dict[str, Any] = dict(
        memory_id="m-k1",
        org=sw.ORG,
        namespace=namespace,
        agent=EXTRACTOR_AGENT,
        user_id="-",
        session_id="-",
        memory_key="k1",
        memory_type="semantic",
        value="ship on Friday",
        confidence=0.8,
        version=3,
        pinned=False,
        created_at=datetime(2026, 1, 5),
        expires_at=None,
        entities=[],
    )
    return MemoryRow(**{**base, **over})


# Fails when the erasure's judge of a document reads the decision's row under the
# namespace's name alone: a labelled write stored the decision in the derived shadow and
# left a move's tombstone there, which no read serves, or the retention window took that
# tombstone, so the decision quoting the person is neither found nor recorded and keeps
# their words after the erasure. A preview's read lists only what the namespace's name
# serves.
@pytest.mark.parametrize("tombstone", [True, False], ids=["tombstone", "no-row-here"])
async def test_the_erasure_finds_a_decision_a_labelled_write_stored_in_the_shadow(
    monkeypatch: pytest.MonkeyPatch, tombstone: bool
) -> None:
    shadow = shadow_of(sw.NS)
    key = (sw.NS, EXTRACTOR_AGENT, "-", "-", "k1")
    rows = {(sw.ORG, shadow, *key[1:]): _stored_row(shadow, version=4)}
    if tombstone:
        rows[(sw.ORG, *key)] = _stored_row(
            sw.NS, tombstoned_at=datetime(2026, 1, 6), source_trace=SUPERSEDED_TRACE
        )
    asked: list[tuple[list[Any], bool]] = []

    async def by_identity(idents: Any, **kw: Any) -> dict[Any, MemoryRow]:
        tombstoned = bool(kw.get("include_tombstoned"))
        asked.append((list(idents), tombstoned))
        return {
            i: rows[i] for i in idents if i in rows and (tombstoned or not rows[i].tombstoned_at)
        }

    async def edges_of_documents(*_a: Any, **_kw: Any) -> list[LineageEdge]:
        return [_edge(2, 1)]

    async def versions(*_a: Any, **_kw: Any) -> dict[Any, Any]:
        return {}  # no record version: judged on its edges

    async def content_authors(*_a: Any, **_kw: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(speaker_decisions, "memory_rows_by_identity_keys", by_identity)
    monkeypatch.setattr(decision_cascade, "memory_rows_by_identity_keys", by_identity)
    monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
    monkeypatch.setattr(decision_sources, "content_authors", content_authors)
    monkeypatch.setattr(speaker_decisions.decision_versions_read, "versions", versions)
    d = sw.meeting(PLANNING, [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)])
    m = DocMatch(
        turn_ids=(1,), labels=("Ana Ruiz",), basis="email", participants=(0,), turn_hashes=()
    )
    person = sw.run_of(sw.stored(sw.request())).person
    found = await speaker_saga._judged_decisions(
        sw.ORG, sw.NS, person, at_heads=[(d, m)], below={}, theirs=lambda *_a: False
    )
    assert [(f.key, f.memory_id, f.quoting) for f in found] == [(key, "m-k1", True)]
    assert asked[-1] == ([(sw.ORG, shadow, *key[1:])], True)
    # A preview's read of the same page lists it not.
    listed = await speaker_decisions.find_decisions(
        sw.ORG,
        sw.NS,
        {PLANNING: set()},
        person_labels={},
        person_turn_ids={(PLANNING, 2): frozenset({1})},
        needles=person.needles,
    )
    assert listed == []
