"""Rank one-hop neighbors in the graph induced by the readable search results."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

Document = tuple[str, str]
Edges = dict[Document, dict[Document, str]]

# Relative only to other neighbors. These weights never mix with BM25 or cosine scores.
WEIGHTS = {
    "references": 1.0,
    "extends": 1.1,
    "corroborates": 1.2,
    "contradicts": 1.4,
    "supersedes": 1.5,
}


@dataclass(frozen=True)
class Neighbor:
    document: Document
    score: float
    seeds: frozenset[Document]


def rank(
    seeds: Sequence[Document], edges: Edges, outgoing: Mapping[Document, set[Document]]
) -> list[Neighbor]:
    """A document votes once, however many of its chunks matched or links it holds.
    Only links between admitted documents count toward a neighbor's degree. Reading
    the degree never adds a second hop.
    """
    ranks = {doc: i for i, doc in enumerate(dict.fromkeys(seeds), 1)}
    visible = ranks.keys() | outgoing.keys()
    votes: dict[Document, dict[Document, float]] = defaultdict(dict)
    for source, position in ranks.items():
        for target, relation in edges.get(source, {}).items():
            if target in outgoing and target not in ranks:
                votes[target][source] = WEIGHTS[relation] / math.sqrt(position)
    found = []
    for target, sources in votes.items():
        degree = len((outgoing[target] & visible) - {target})
        # A bridge earns a diminishing bonus for each additional distinct source.
        bridge = 1 + math.log2(len(sources)) / 4
        score = max(sources.values()) * bridge / math.sqrt(max(1, degree))
        found.append(Neighbor(target, score, frozenset(sources)))
    return sorted(found, key=lambda n: (-n.score, n.document))
