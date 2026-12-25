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
from tests.unit.fusion_fake import DEFAULT_FUSION


def _hit(n: int, kind: str = "", *, created: str | None = None) -> _SearchHit:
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
        created_at=created,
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


def _served(
    hits: list[_SearchHit], mode: str, top_k: int, **fields: object
) -> tuple[list[_SearchHit], int]:
    """The relevance page a search of `fields` serves of the head `hits`, and how many
    documents with no creation time it left out for good."""
    renderer = knowledge_search._SearchRenderer(
        input=KnowledgeSearchInput.model_validate(
            {
                "org": "acme",
                "namespace": "team",
                "query": "refunds",
                "top_k": top_k,
                "machine_authored": mode,
                **fields,
            }
        ),
        embedder=None,  # type: ignore[arg-type]
        query_vec=[],
        endpoint="",
        pool=0,
        skipped=[],
        marked=False,
        document_fields=True,
        fusion=DEFAULT_FUSION,
    )
    top, _, cursor, no_created_at = renderer._served_page(hits, PageEdge(), {}, None, frozenset())
    assert cursor is None
    return top, no_created_at


@pytest.mark.parametrize(("mode", "first"), [("demote", "kb://11.md"), ("include", "kb://1.md")])
def test_a_persons_hit_below_ten_machine_hits_is_on_the_first_page(mode: str, first: str) -> None:
    page, _ = _served(RANKED, mode, 10)
    assert len(page) == 10 and _uris(page)[0] == first


DAY = "2026-01-05T00:00:00Z"
CREATED = {"date": "created", "since": "2026-01-01T00:00:00Z"}


def test_an_uncreated_hit_above_the_served_page_is_counted_under_exclude() -> None:
    # Fails when the hits left out for no creation time are counted against the order
    # before `exclude` drops the machine hits: U ranks above P1 as served, yet the two
    # machine hits above it put it past the page.
    hits = [
        _hit(1, "bot", created=DAY),
        _hit(2, "agent", created=DAY),
        _hit(3, "person"),
        _hit(4, "person", created=DAY),
        _hit(5, "person", created=DAY),
        _hit(6, "person", created=DAY),
    ]
    top, no_created_at = _served(hits, "exclude", 2, **CREATED)
    assert _uris(top) == ["kb://4.md", "kb://5.md"] and no_created_at == 1


def test_a_demoted_uncreated_hit_below_the_served_page_is_not_counted() -> None:
    # Fails when the hits left out for no creation time are counted against the order
    # before `demote` moves the agent's hit below the people's: it ranks past the page.
    hits = [
        _hit(1, "agent"),
        _hit(2, "person", created=DAY),
        _hit(3, "person", created=DAY),
        _hit(4, "bot", created=DAY),
    ]
    top, no_created_at = _served(hits, "demote", 1, **CREATED)
    assert _uris(top) == ["kb://2.md"] and no_created_at == 0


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
