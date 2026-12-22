"""`machine_authored` on a knowledge read: `demote` serves what bots and agents wrote
after the rest (a stable partition), `exclude` leaves it out, `include` keeps the rank
order; the order is applied before the page is cut."""

from __future__ import annotations

import pytest

from server.knowledge.api.models_knowledge import (
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import knowledge_search, repo_docs
from server.knowledge.app.knowledge_search import machine_order
from server.knowledge.domain.search_cursor import PageEdge


def _hit(n: int, kind: str = "") -> _SearchHit:
    return _SearchHit(
        source_uri=f"kb://{n}.md",
        chunk_idx=0,
        content=f"passage {n}",
        tags=[],
        distance=0.1,
        similarity=0.9,
        namespace="team",
        revision=1,
        author_kind=kind,
    )


def _uris(hits: list[_SearchHit]) -> list[str]:
    return [h.source_uri for h in hits]


HITS = [_hit(1, "bot"), _hit(2, "person"), _hit(3, "agent"), _hit(4), _hit(5, "bot")]


def test_demote_is_a_stable_partition() -> None:
    assert _uris(machine_order(HITS, "demote")) == [
        "kb://2.md",
        "kb://4.md",
        "kb://1.md",
        "kb://3.md",
        "kb://5.md",
    ]


def test_exclude_drops_what_machines_wrote() -> None:
    assert _uris(machine_order(HITS, "exclude")) == ["kb://2.md", "kb://4.md"]


def test_include_keeps_the_rank_order() -> None:
    assert machine_order(HITS, "include") == HITS


def test_an_unknown_kind_is_not_a_machine() -> None:
    hits = [_hit(1), _hit(2, "person")]
    assert machine_order(hits, "exclude") == hits


RANKED = [_hit(n, "bot") for n in range(1, 11)] + [_hit(11, "person")]


@pytest.mark.parametrize(("mode", "first"), [("demote", "kb://11.md"), ("include", "kb://1.md")])
def test_a_persons_hit_below_ten_machine_hits_is_on_the_first_page(mode: str, first: str) -> None:
    query = KnowledgeSearchInput(
        org="acme", namespace="team", query="refunds", top_k=10, machine_authored=mode
    )
    page, cursor = knowledge_search._page(query, RANKED, PageEdge())
    assert len(page) == 10 and _uris(page)[0] == first and cursor is None


def _merged(mode: str) -> list[_SearchHit]:
    """The repository merge of the first five ranked hits and the rest, cut to ten."""
    query = KnowledgeSearchInput(
        org="acme", namespace="team", query="refunds", top_k=10, machine_authored=mode
    )
    base = KnowledgeSearchOutput(results=RANKED[:5], embedding_model="fake")
    out, _ = repo_docs._merge_output(
        base, RANKED[5:], query, base_seen=frozenset(), extra_seen=frozenset()
    )
    return out.results


def test_the_repository_merge_orders_before_its_cut() -> None:
    page = _merged("demote")
    assert len(page) == 10 and _uris(page)[0] == "kb://11.md"
    assert _uris(_merged("exclude")) == ["kb://11.md"]
