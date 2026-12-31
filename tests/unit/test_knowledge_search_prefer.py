"""What a document search's preferences and rewrite leg do to its answer: `prefer`
reorders the hits the legs ranked from what the head read, a rewrite the search could not
run is named in `applied`, and a request asks the model for its rewrite once."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import knowledge_search, links_read, rewrite_leg
from server.knowledge.app.source_filter import SourceSelection
from server.knowledge.domain.lifecycle import LifecycleMap
from tests.unit.test_knowledge_search_evidence import _chunk, _row, _search
from tests.unit.test_links_read_replaces import _link

ROWS = [_row("docs/old.md", {}), _row("docs/new.md", {})]
CHUNKS = [_chunk("docs/old.md", score=0.81), _chunk("docs/new.md", at=5, score=0.80)]


async def test_prefer_current_ranks_a_live_document_over_the_one_it_replaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `current` leaves a replaced document above its live replacement, reads
    the replacements of a search that prefers nothing, reads the links twice for a
    search that also folds copies, or drops the replaced hit."""
    asked: list[list[tuple[str, str]]] = []

    async def replaces_naming(org: str, docs: list[tuple[str, str]]) -> list[Any]:
        asked.append(sorted(docs))
        return [_link(("team", "docs/new.md"), ("team", "docs/old.md"), version=1)]

    monkeypatch.setattr(links_read, "replaces_naming", replaces_naming)
    out = await _search(monkeypatch, ROWS, CHUNKS, lifecycles=LifecycleMap())
    assert [h.source_uri for h in out.results] == ["docs/old.md", "docs/new.md"]
    assert asked == []
    out = await _search(monkeypatch, ROWS, CHUNKS, lifecycles=LifecycleMap(), prefer=["current"])
    assert [h.source_uri for h in out.results] == ["docs/new.md", "docs/old.md"]
    assert asked == [[("team", "docs/new.md"), ("team", "docs/old.md")]]
    assert out.applied == []
    out = await _search(
        monkeypatch, ROWS, CHUNKS, lifecycles=LifecycleMap(), prefer=["current"], dedupe=True
    )
    assert [h.source_uri for h in out.results] == ["docs/new.md"]
    assert len(asked) == 2


async def test_a_search_served_as_text_applies_no_preference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A search whose caller serves its hits as text reads none of their documents.
    Fails when a preference reorders its hits or reads the replaces links for them, or
    its answer does not name the preference served as none."""
    asked: list[list[tuple[str, str]]] = []

    async def replaces_naming(org: str, docs: list[tuple[str, str]]) -> list[Any]:
        asked.append(sorted(docs))
        return [_link(("team", "docs/new.md"), ("team", "docs/old.md"), version=1)]

    monkeypatch.setattr(links_read, "replaces_naming", replaces_naming)
    out = await _search(
        monkeypatch,
        ROWS,
        CHUNKS,
        lifecycles=LifecycleMap(),
        prefer=["current"],
        document_fields=False,
    )
    assert [h.source_uri for h in out.results] == ["docs/old.md", "docs/new.md"]
    assert asked == []
    assert [a.model_dump(exclude_none=True) for a in out.applied] == [
        {"field": "prefer", "requested": ["current"], "served": [], "reason": "documents_unread"}
    ]


async def test_a_rewrite_the_deployment_turned_off_is_named_in_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a search asked to rewrite, under `search_rewrite_enabled` off, answers
    as if it had, or reorders its hits."""
    out = await _search(monkeypatch, ROWS, CHUNKS, rewrite="on")
    assert [h.source_uri for h in out.results] == ["docs/old.md", "docs/new.md"]
    assert [a.model_dump(exclude_none=True) for a in out.applied] == [
        {
            "field": "rewrite",
            "requested": "on",
            "served": "off",
            "setting": "search_rewrite_enabled",
        }
    ]


@pytest.mark.parametrize(
    ("fields", "rewrite", "rows"),
    [
        ({}, False, 5),
        ({"prefer": ["recent"]}, False, 15),
        ({"prefer": ["current"]}, False, 15),
        ({"prefer": ["recent"], "search_mode": "lexical"}, False, 5),
        ({"prefer": ["recent", "current"], "search_mode": "lexical"}, False, 15),
        ({"prefer": ["recent"], "search_mode": "semantic"}, False, 5),
        ({"prefer": ["recent"], "search_mode": "semantic"}, True, 15),
        ({"prefer": ["recent"], "query": "q"}, False, 5),
    ],
)
def test_a_preference_asks_the_legs_for_rows_past_the_page(
    fields: dict[str, Any], rewrite: bool, rows: int
) -> None:
    """Fails when a preferred hit the legs ranked just past the page cannot move onto it,
    or a preference that cannot apply fetches rows for nothing: `recent` where one leg
    runs alone, in a lexical search, a semantic search without the rewrite leg, or a
    hybrid search with no word to rank by."""
    asked = KnowledgeSearchInput.model_validate(
        {"org": "acme", "namespace": "team", "query": "harbour lights", "top_k": 5}
        | {"collapse_sections": False, **fields}
    )
    preferred = knowledge_search.served_preferences(asked, rewrite=rewrite)
    assert knowledge_search.page_rows(asked, 0, preferred=preferred) == rows


@pytest.mark.parametrize("prefer", [["current", "authoritative"], ["recent"]])
async def test_a_preference_over_a_search_that_found_nothing_answers_nothing(
    monkeypatch: pytest.MonkeyPatch, prefer: list[str]
) -> None:
    """Fails when a search that ranked no hit, such as one of an empty namespace or of a
    source filter that selects nothing, fails on its preferences."""
    out = await _search(monkeypatch, ROWS, [], lifecycles=LifecycleMap(), prefer=prefer)
    assert out.results == []


async def test_recent_in_a_ranking_of_one_leg_is_named_served_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `recent` adds the recency leg's term to a ranking no leg fused, or the
    answer does not say it served `recent` off."""
    out = await _search(monkeypatch, ROWS, CHUNKS, prefer=["recent"], search_mode="semantic")
    assert [h.source_uri for h in out.results] == ["docs/old.md", "docs/new.md"]
    assert [a.model_dump(exclude_none=True) for a in out.applied] == [
        {"field": "prefer", "requested": ["recent"], "served": [], "reason": "unfused"}
    ]


@pytest.mark.parametrize("mode", ["hybrid", "semantic"])
async def test_a_source_filter_that_selects_nothing_names_neither_hint(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """A search whose source filter selects nothing ranks no hit and asks no model. Fails
    when its answer names `prefer` or `rewrite` served otherwise, or names one and not
    the other."""

    async def resolve(_input: Any, **_kw: Any) -> rewrite_leg.Rewrite:
        raise AssertionError("a search that reads nothing asks no model")

    monkeypatch.setattr(rewrite_leg, "resolve", resolve)
    out = await _search(
        monkeypatch,
        ROWS,
        CHUNKS,
        selected=SourceSelection.of([]),
        prefer=["recent"],
        rewrite="on",
        search_mode=mode,
    )
    assert out.results == []
    assert not {a.field for a in out.applied} & {"prefer", "rewrite"}


async def test_a_rewrite_an_earlier_page_resolved_asks_no_model_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a wider page of a search asks the model for its rewrite again instead
    of reusing the leg its first page resolved, or loses that page's `applied` entry."""

    async def resolve(_input: Any, **_kw: Any) -> rewrite_leg.Rewrite:
        raise AssertionError("the rewrite was resolved already")

    monkeypatch.setattr(rewrite_leg, "resolve", resolve)
    resolved = rewrite_leg.Rewrite(
        [], rewrite_leg.clamp(KnowledgeSearchInput(org="acme", namespace="team", query="lamp"))
    )
    out = await _search(monkeypatch, ROWS, CHUNKS, resolved_rewrite=resolved, rewrite="on")
    assert [a.setting for a in out.applied] == ["search_rewrite_enabled"]


async def test_an_embedding_that_fails_the_search_cancels_its_rewrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rewrite's model call outlives a search its query embedding failed."""
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def resolve(_input: Any, **_kw: Any) -> rewrite_leg.Rewrite:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("unreachable")

    async def embed(_embedder: Any, _text: str, **_kw: Any) -> list[float]:
        await started.wait()
        raise RuntimeError("embedder down")

    monkeypatch.setattr(rewrite_leg, "resolve", resolve)
    monkeypatch.setattr(knowledge_search, "bounded_embed", embed)
    with pytest.raises(RuntimeError, match="embedder down"):
        await _search(monkeypatch, ROWS, CHUNKS, rewrite="on")
    assert cancelled.is_set()


def test_a_cursor_digests_prefer_and_rewrite_only_when_they_are_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A date-ordered cursor of a request that sends neither field, or sends `prefer: []`
    and `rewrite: "off"`, digests what a build without the fields digests, so a cursor
    either build issued reads on the other; setting either holds the cursor to it. Fails
    when an unset field joins the digest, or a set one does not."""
    digested: list[dict[str, Any]] = []
    digest = knowledge_search.filters_digest

    def recorded(filters: dict[str, Any]) -> str:
        digested.append(filters)
        return digest(filters)

    monkeypatch.setattr(knowledge_search, "filters_digest", recorded)
    base = {"org": "acme", "namespace": "team", "query": "q", "search_mode": "lexical"}

    def cursor(**fields: Any) -> str:
        asked = KnowledgeSearchInput.model_validate({**base, "order": "recent", **fields})
        return knowledge_search._cursor_digest(asked)

    plain = cursor()
    assert not {"prefer", "rewrite"} & set(digested[-1])
    assert cursor(prefer=[], rewrite="off") == plain
    assert not {"prefer", "rewrite"} & set(digested[-1])
    assert len({plain, cursor(prefer=["recent"]), cursor(rewrite="on")}) == 3


async def test_the_querys_vector_and_its_rewrite_name_the_namespaces_the_search_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the query's embedding or the rewrite's is made without the search's
    reads, so an org's route never carries a query whose namespaces it serves, or carries
    one it does not."""
    from server.llm.embedding_route import Reads

    seen: list[Any] = []

    async def embed(_embedder: Any, _query: str, *, reads: Any) -> list[float]:
        seen.append(("embed", reads))
        return [1.0]

    async def resolve(_inp: Any, *, reads: Any) -> rewrite_leg.Rewrite:
        seen.append(("rewrite", reads))
        return rewrite_leg.NOT_ASKED

    monkeypatch.setattr(knowledge_search, "embed_query", embed)
    monkeypatch.setattr(rewrite_leg, "resolve", resolve)
    await _search(monkeypatch, ROWS, CHUNKS)
    reads = Reads.of("acme", ["team"])
    assert sorted(seen) == [("embed", reads), ("rewrite", reads)]
