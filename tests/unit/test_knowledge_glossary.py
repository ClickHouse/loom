"""`glossary` on knowledge.search without a server: the two refusals, their codes and
fixes, the share of `top_k` the glossary may add, the checks on `glossary_namespaces`,
and the ordinary answer when a namespace could not be matched in full."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.core import errors
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeSearchOutput
from server.knowledge.app import glossary_search
from server.knowledge.app.glossary_search import glossary_room
from server.knowledge.domain.search_order import check_glossary
from server.memory.app.search.term_leg import NamedDefinitions
from server.memory.domain.definition_check import SharedDefinition
from server.memory.domain.definitions import Name
from server.settings import settings


@pytest.mark.parametrize(
    ("search_mode", "order", "refusal", "fix"),
    [
        ("semantic", "relevance", errors.GlossaryNeedsLexicalError, "Set search_mode"),
        ("lexical", "recent", errors.GlossaryOrderRecentError, "Set order"),
    ],
)
def test_glossary_is_refused_where_it_cannot_add_a_passage(
    search_mode: str, order: str, refusal: type[errors.ValidationError], fix: str
) -> None:
    with pytest.raises(refusal) as refused:
        check_glossary(search_mode=search_mode, order=order)
    assert refused.value.status_code == 422
    assert str(refused.value).startswith(fix)


@pytest.mark.parametrize("search_mode", ["hybrid", "lexical"])
def test_glossary_is_served_in_a_mode_with_a_lexical_leg(search_mode: str) -> None:
    check_glossary(search_mode=search_mode, order="relevance")


@pytest.mark.parametrize(("top_k", "room"), [(1, 1), (4, 1), (7, 1), (8, 2), (100, 25)])
def test_the_glossary_adds_a_quarter_of_top_k_and_at_least_one(top_k: int, room: int) -> None:
    assert glossary_room(top_k) == room


def _input(**fields: object) -> KnowledgeSearchInput:
    return KnowledgeSearchInput.model_validate(
        {"org": "o", "namespace": "n", "query": "q", **fields}
    )


def test_at_most_eight_glossary_namespaces_are_compared() -> None:
    eight = [f"ns-{i}" for i in range(8)]
    assert _input(glossary=True, glossary_namespaces=eight).glossary_namespaces == eight
    with pytest.raises(ValidationError, match="at most 8"):
        _input(glossary=True, glossary_namespaces=[*eight, "ns-8"])


def test_glossary_namespaces_without_glossary_are_refused() -> None:
    with pytest.raises(ValidationError, match="glossary_namespaces needs glossary"):
        _input(glossary_namespaces=["n"])


ARR = {"term": "annual recurring revenue", "aliases": ["ARR", "bookings"], "body": "Yearly."}


def _named_arr(kept: list[str]) -> NamedDefinitions:
    """ARR's definition as the term leg serves it, holding `kept` of its names."""
    d = SharedDefinition(
        "definition/arr", ARR, ("o", "n"), datetime.now(UTC), "event-1", 1, "a" * 64
    )
    return NamedDefinitions("complete", [d], {d.memory_key: kept})


def _ordinary() -> Any:
    async def search(input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        return KnowledgeSearchOutput(results=[], embedding_model="fake")

    return search


@pytest.fixture
def searched(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The names each extra pass searched; the pass itself adds nothing."""
    passes: list[list[str]] = []

    async def compared(input: KnowledgeSearchInput) -> list[str]:
        return input.glossary_namespaces or [input.namespace]

    async def added(input: Any, served: Any, names: list[str]) -> list[Any]:
        passes.append(names)
        return []

    monkeypatch.setattr(glossary_search, "compared_namespaces", compared)
    monkeypatch.setattr(glossary_search, "_added", added)
    monkeypatch.setattr(settings, "memory_term_leg_wait_ms", 20)
    return passes


@pytest.mark.parametrize("limit", ["capped", "timed_out", "slow", "failed"])
async def test_a_namespace_matched_in_part_leaves_the_ordinary_answer(
    limit: str, searched: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace past the definitions ceiling, the matching budget or the
    wait, or one whose read fails, lets a pass run, fails the search, or is not named in
    the status; a namespace that matched the definition beside it does not lift the
    limit."""

    async def named(org: str, namespace: str, query: str) -> NamedDefinitions:
        if namespace == "full":
            return _named_arr(["annual recurring revenue", "ARR"])
        if limit == "slow":
            await asyncio.sleep(1)
        if limit == "failed":
            raise RuntimeError("shared read failed")
        return NamedDefinitions(limit)  # type: ignore[arg-type]

    monkeypatch.setattr(glossary_search, "named_definitions", named)
    input = _input(query="what is our ARR", glossary=True, glossary_namespaces=["full", "part"])
    got: Any = await glossary_search.search(input, _ordinary())
    assert got.results == [] and searched == []
    status = "timed_out" if limit == "slow" else limit
    assert got.glossary.model_dump() == {"status": status, "definitions": []}


async def test_matching_runs_while_the_ordinary_search_does(
    searched: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the definitions are read only after the ordinary search."""

    matched = asyncio.Event()

    async def named(org: str, namespace: str, query: str) -> NamedDefinitions:
        matched.set()
        return _named_arr(["annual recurring revenue", "ARR"])

    async def ordinary(input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        # Returns only once the match has run: it times out if matching waits for it.
        await asyncio.wait_for(matched.wait(), 1)
        return KnowledgeSearchOutput(results=[], embedding_model="fake")

    monkeypatch.setattr(glossary_search, "named_definitions", named)
    input = _input(query="what is our ARR", glossary=True)
    got: Any = await glossary_search.search(input, ordinary)
    assert got.glossary.status == "expanded"
    assert searched == [["annual recurring revenue"]]


async def test_a_name_another_definition_took_is_not_searched(
    searched: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the pass searches a name the definition's value holds but a definition
    promoted later took from it (`bookings` here)."""

    async def named(org: str, namespace: str, query: str) -> NamedDefinitions:
        return _named_arr(["annual recurring revenue", "ARR"])

    monkeypatch.setattr(glossary_search, "named_definitions", named)
    got: Any = await glossary_search.search(
        _input(query="what is our ARR", glossary=True), _ordinary()
    )
    assert got.glossary.status == "expanded"
    assert searched == [["annual recurring revenue"]]


def test_the_names_searched_are_those_the_query_lacks_and_the_index_holds() -> None:
    names = ["annual recurring revenue", "ARR", "Annual Recurring Revenue", "AR"]
    # `ARR` is in the query, the second spelling folds onto the first, `AR` is too short
    # for the lexical index.
    assert glossary_search.other_names("what is our ARR", names) == ["annual recurring revenue"]
    # Each name once, in the order first written.
    spelled = ["run rate", "annual recurring revenue", "Run Rate"]
    assert glossary_search.other_names("ARR", spelled) == ["run rate", "annual recurring revenue"]


@pytest.mark.parametrize(
    ("text", "held"),
    [
        ("Our ARR grew.", "ARR"),
        ("Annual Recurring Revenue rose.", "annual recurring revenue"),
        ("The BARRIER held.", None),
        ("Revenue grew in the year.", None),
    ],
)
def test_a_passage_is_added_only_for_a_whole_name(text: str, held: str | None) -> None:
    names = [(n, Name.of(n)) for n in ("ARR", "annual recurring revenue")]
    assert glossary_search.held_name(text, names) == held


async def test_a_failed_pass_over_the_other_names_leaves_the_ordinary_answer(
    searched: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an error in the pass that searches the other names fails the search."""

    async def named(org: str, namespace: str, query: str) -> NamedDefinitions:
        return _named_arr(["annual recurring revenue", "ARR"])

    async def broken(input: Any, served: Any, names: list[str]) -> list[Any]:
        raise RuntimeError("lexical read failed")

    monkeypatch.setattr(glossary_search, "named_definitions", named)
    monkeypatch.setattr(glossary_search, "_added", broken)
    got: Any = await glossary_search.search(
        _input(query="what is our ARR", glossary=True), _ordinary()
    )
    assert got.results == []
    assert got.glossary.model_dump() == {"status": "failed", "definitions": []}


async def test_a_refused_request_reads_no_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a request the glossary refuses (422) is first checked as a read of each
    compared namespace, which could answer 403 instead."""

    async def compared(input: KnowledgeSearchInput) -> list[str]:
        raise AssertionError("read before the request was checked")

    monkeypatch.setattr(glossary_search, "compared_namespaces", compared)
    with pytest.raises(errors.GlossaryNeedsLexicalError):
        await glossary_search.search(
            _input(glossary=True, search_mode="semantic", glossary_namespaces=["other"]),
            _ordinary(),
        )


async def test_a_failed_ordinary_search_stops_the_matching(
    searched: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the matching keeps running after the ordinary search failed."""
    stopped = asyncio.Event()

    async def named(org: str, namespace: str, query: str) -> NamedDefinitions:
        try:
            await asyncio.sleep(5)
        finally:
            stopped.set()
        return NamedDefinitions("complete")

    async def failing(input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        await asyncio.sleep(0.01)
        raise RuntimeError("ordinary search failed")

    monkeypatch.setattr(glossary_search, "named_definitions", named)
    with pytest.raises(RuntimeError, match="ordinary search failed"):
        await glossary_search.search(_input(query="ARR", glossary=True), failing)
    await asyncio.wait_for(stopped.wait(), 1)


async def test_a_name_one_namespace_lost_is_not_searched(
    searched: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the pass searches a name one compared namespace's copy keeps but a
    later definition took from another's."""

    async def named(org: str, namespace: str, query: str) -> NamedDefinitions:
        kept = ["annual recurring revenue", "ARR", "bookings"]
        return _named_arr(kept if namespace == "finance" else kept[:2])

    monkeypatch.setattr(glossary_search, "named_definitions", named)
    input = _input(query="what is our ARR", glossary=True, glossary_namespaces=["finance", "sales"])
    got: Any = await glossary_search.search(input, _ordinary())
    assert got.glossary.status == "expanded"
    assert searched == [["annual recurring revenue"]]


def test_an_ordinary_hit_carries_no_glossary_name() -> None:
    from server.knowledge.api.models_knowledge import _SearchHit

    fields = {"source_uri": "u", "chunk_idx": 0, "content": "c", "tags": [], "distance": 0.5}
    assert "glossary_name" not in _SearchHit(**fields, similarity=0.5).model_dump()
    added = _SearchHit(**fields, similarity=0.5, glossary_name="ARR").model_dump()
    assert added["glossary_name"] == "ARR"
