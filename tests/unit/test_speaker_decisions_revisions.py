"""`speaker_decisions`: a decision quotes the person when a quote is their turn in the map of
the revision its edge cites, `cited_revisions` names the revisions a speaker erasure reads
those maps at, and `find_decisions` judges the edges its caller read already.

A defect these fail on: a quote judged against the person's turns at another revision than
the one it was said in (a turn number names another turn there), a revision read from an
edge that no longer serves its decision, or the edges of a page read twice.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import pytest

from server.memory.app import speaker_decisions
from server.memory.domain.decision_verdicts import PersonWords
from server.memory.domain.lineage import LineageEdge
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
    assert found.source_class == ""
    assert speaker_decisions._judged(his.key, row, [his], None, *rest) == []
    # A decision copied from outside Loom names its class, so the preview's outcome of it
    # is fenced.
    copied = row.model_copy(update={"source_class": "imported"})
    [found] = speaker_decisions._judged(hers.key, copied, [hers], None, *rest)
    assert found.source_class == "imported"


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

    async def rows(org: str, keys: Any) -> dict[Any, Any]:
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
