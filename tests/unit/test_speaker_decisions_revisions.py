"""`speaker_decisions`: a decision quotes the person when a quote is their turn in the map of
the revision its edge cites, and `cited_revisions` names the revisions a speaker erasure
reads those maps at.

A defect these fail on: a quote judged against the person's turns at another revision than
the one it was said in (a turn number names another turn there), or a revision read from
an edge that no longer serves its decision.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Any

import pytest

from server.memory.app import speaker_decisions
from server.memory.domain.lineage import LineageEdge
from server.memory.store import decision_sources
from tests.unit import speaker_world as sw

PLANNING = "zoom://acme/meetings/planning"
STANDUP = "zoom://acme/meetings/standup"


def _edge(revision: int, turn: int, *, uri: str = PLANNING, state: str = "live") -> LineageEdge:
    edge = sw.mined_edge(sw.decision("k1", uri), sw.NS, uri, revision, turn)
    return dataclasses.replace(edge, state=state)


def test_a_quote_is_the_persons_turn_only_in_the_map_of_the_revision_its_edge_cites() -> None:
    edge = _edge(2, 1)
    assert speaker_decisions._quotes_turn([edge], {}, {(PLANNING, 2): frozenset({1})})
    # Turn 1 of another revision is another turn, and the person's turn 2 is not quoted.
    assert not speaker_decisions._quotes_turn([edge], {}, {(PLANNING, 3): frozenset({1})})
    assert not speaker_decisions._quotes_turn([edge], {}, {(PLANNING, 2): frozenset({2})})
    assert not speaker_decisions._quotes_turn([edge], {}, {(STANDUP, 2): frozenset({1})})


async def test_cited_revisions_name_each_served_edges_known_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, list[str]]] = []
    edges = [
        _edge(2, 1),
        _edge(3, 4),
        _edge(1, 1, state="kept"),  # its document gone, the decision still served
        _edge(0, 1),  # a revision not known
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
    found = await speaker_decisions.cited_revisions(sw.ORG, sw.NS, [STANDUP, PLANNING, STANDUP])
    assert found == {PLANNING: {1, 2, 3}, STANDUP: {4}}
    assert asked == [(sw.NS, [PLANNING, STANDUP])]
    assert await speaker_decisions.cited_revisions(sw.ORG, sw.NS, []) == {}
    assert len(asked) == 1
