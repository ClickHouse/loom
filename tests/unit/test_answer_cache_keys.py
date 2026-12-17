"""The keys of three answer caches: the counts of `memory.list`, the walks of
`facts.traverse` and the triples of a search query. A key holds the org as text (the count
and walk keys the namespace too) and a digest of the other members, so its size does not
follow the text a request sent, and two requests that differ in any member keep separate
entries."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.tag_sql import list_tag_filter
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.llm import client as llm_client
from server.llm.client import LLMResult
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryListInput
from server.memory.api.models_facts import FactsTraverseInput, FactsTraverseOutput
from server.memory.app import facts, query, search_llm
from server.memory.app.graph_write_marks import LastWrite
from server.memory.app.served_superseded import served_flags
from server.observability import genai

LONG, SHORT = 100_000, 10


@pytest.fixture
def counts(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, Any]]]:
    """The reads of a listing stood in; the arguments of each count read."""
    seen: list[dict[str, Any]] = []

    async def namespace_version(org: str, ns: str, **kw: Any) -> int:
        return 4200

    async def list_by_namespace(identity: Any, **kw: Any) -> list[Any]:
        return []

    async def count_by_namespace(identity: Any, **kw: Any) -> int:
        seen.append(kw)
        return 0

    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count_by_namespace)
    query.reset_list_counts_cache()
    yield seen
    query.reset_list_counts_cache()


@pytest.fixture
def completions(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """A request of org `acme` whose completion is stood in; the text of each one asked."""
    asked: list[str] = []

    class _LLM:
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            asked.append(user)
            return LLMResult(
                text='[{"s": "alice", "v": "visit", "o": "paris"}]',
                tokens_in=1,
                tokens_out=1,
                provider="fake",
                model="m",
            )

    monkeypatch.setattr(llm_client, "get_llm_client", lambda: _LLM())
    search_llm._QUERY_ENTITY_CACHE.clear()
    genai.set_identity(org="acme", namespace="team", operation="memory.search")
    try:
        yield asked
    finally:
        genai._identity.set(None)
        search_llm._QUERY_ENTITY_CACHE.clear()


@pytest.fixture
def walks(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """The graph marks and the walk stood in; the seed of each walk made."""
    made: list[str] = []

    async def marks(org: str, ns: str) -> LastWrite:
        return LastWrite(written=None, started=datetime.now(UTC))

    async def walk(input: FactsTraverseInput) -> FactsTraverseOutput:
        made.append(input.seed_entity)
        return FactsTraverseOutput(seed=input.seed_entity, nodes=[])

    monkeypatch.setattr(facts, "_after_own_projections", marks)
    monkeypatch.setattr(facts, "_handle_facts_traverse_uncached", walk)
    facts.reset_traverse_cache()
    yield made
    facts.reset_traverse_cache()


def _list(**kw: Any) -> MemoryListInput:
    return MemoryListInput(**({"org": "acme", "namespace": "team", "agent": "*"} | kw))


def _walk(**kw: Any) -> FactsTraverseInput:
    return FactsTraverseInput(**({"org": "acme", "namespace": "team", "seed_entity": "alice"} | kw))


async def _counted(input: MemoryListInput, **ids: Any) -> tuple[int, int]:
    """The counts of `input` as the listing asks for them, with these id filters."""
    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    id_filter: Any = {
        "ref_states": None,
        "id_prefix": "",
        "applies": "",
        "ended_lineages": [],
        "merged": [],
    } | ids
    return await query._list_counts(
        input,
        identity,
        list_tag_filter(input.tags, every=input.tags_every),
        served_flags(input),
        WHOLE_NAMESPACE,
        "4200",
        id_filter,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["prefix", "source_trace", "tags"])
async def test_a_list_count_key_is_as_long_for_a_long_text_as_for_a_short_one(
    counts: list[dict[str, Any]], field: str
) -> None:
    for size in (LONG, SHORT):
        text = "x" * size
        await query._handle_memory_list(_list(**{field: [text] if field == "tags" else text}))
    long, short = (len(repr(key)) for key in query._list_counts_cache._items)
    assert long == short


def test_a_walk_key_is_as_long_for_a_long_seed_as_for_a_short_one() -> None:
    long = facts._traverse_key(_walk(seed_entity="a" * LONG, relations=["r" * LONG]))
    short = facts._traverse_key(_walk(seed_entity="a" * SHORT, relations=["r" * SHORT]))
    assert long != short and len(repr(long)) == len(repr(short))


@pytest.mark.asyncio
async def test_a_query_triples_key_is_as_long_for_a_long_query_as_for_a_short_one(
    completions: list[str],
) -> None:
    for size in (LONG, SHORT):
        await search_llm.extract_query_triples_llm("q" * size)
    long, short = (len(key) for key in search_llm._QUERY_ENTITY_CACHE._items)
    assert long == short


# One member of a listing changed at a time: a request field, or an id filter the
# listing derives from one.
_LIST_BASE: dict[str, Any] = {"prefix": "p", "tags": ["t"], "contains": "c"}
_LIST_CHANGES: list[tuple[dict[str, Any], dict[str, Any]]] = [
    ({"prefix": "q"}, {}),
    ({"tags": ["t", "u"]}, {}),
    ({"tags_every": True}, {}),
    ({"contains": "d"}, {}),
    ({"source_trace": "s"}, {}),
    ({"memory_type": "episodic"}, {}),
    ({"agent": "a"}, {}),
    ({"user_id": "u"}, {}),
    ({"session_id": "s"}, {}),
    ({"pinned_only": True}, {}),
    ({"conflicted_only": True}, {}),
    ({"undecided_only": True}, {}),
    ({"include_tombstoned": True}, {}),
    ({"include_proposed": True}, {}),
    ({}, {"id_prefix": "0123"}),
    ({}, {"applies": "session"}),
]


@pytest.mark.asyncio
async def test_two_listings_that_differ_in_one_member_keep_separate_counts(
    counts: list[dict[str, Any]],
) -> None:
    await _counted(_list(**_LIST_BASE))
    await _counted(_list(**_LIST_BASE))
    # the same request twice: one entry, and one read each of the total and of today
    assert len(query._list_counts_cache) == 1 and len(counts) == 2
    for n, (fields, ids) in enumerate(_LIST_CHANGES, 2):
        await _counted(_list(**(_LIST_BASE | fields)), **ids)
        assert len(query._list_counts_cache) == n, (fields, ids)
    assert len(counts) == 2 * (1 + len(_LIST_CHANGES))


_WALK_CHANGES: list[dict[str, Any]] = [
    {"seed_entity": "bob"},
    {"max_hops": 3},
    {"top_k_per_hop": 5},
    {"min_co_occur": 2},
    {"max_nodes": 50},
    {"as_of": datetime(2020, 1, 1, tzinfo=UTC)},
    {"relations": ["works at"]},
    {"relations": ["works at", "lives in"]},
    {"labeled": True},
    {"hub_degree": 7},
    {"hub_share": 0.25},
    {"rank_by": "co_occur"},
]


@pytest.mark.asyncio
async def test_two_walks_that_differ_in_one_member_keep_separate_entries(
    walks: list[str],
) -> None:
    await facts._remembered_walk(_walk())
    await facts._remembered_walk(_walk(seed_entity="  Alice "))  # the seed as the key folds it
    assert len(facts._walks) == 1 and walks == ["alice"]
    for n, change in enumerate(_WALK_CHANGES, 2):
        await facts._remembered_walk(_walk(**change))
        assert len(facts._walks) == n, change
    assert len(walks) == 1 + len(_WALK_CHANGES)


@pytest.mark.asyncio
async def test_two_queries_that_differ_keep_separate_triples(completions: list[str]) -> None:
    first = await search_llm.extract_query_triples_llm("where did alice visit")
    again = await search_llm.extract_query_triples_llm("  Where did Alice visit ")
    assert first == again == [("alice", "visit", "paris")]
    assert len(search_llm._QUERY_ENTITY_CACHE) == 1 and len(completions) == 1
    await search_llm.extract_query_triples_llm("where did bob visit")
    assert len(search_llm._QUERY_ENTITY_CACHE) == 2 and len(completions) == 2


@pytest.mark.asyncio
async def test_a_key_names_its_org_and_namespace_as_text(
    counts: list[dict[str, Any]], completions: list[str]
) -> None:
    await _counted(_list(**_LIST_BASE))
    (count_key,) = query._list_counts_cache._items
    assert "acme" in count_key and "team" in count_key
    walk_key = facts._traverse_key(_walk())
    assert walk_key[:2] == ("acme", "team")
    # the triples are kept per org: the org leads the key
    await search_llm.extract_query_triples_llm("where did alice visit")
    (triples_key,) = search_llm._QUERY_ENTITY_CACHE._items
    assert triples_key.startswith("acme\0TRIPLES:")
    # another org or namespace is another entry
    await _counted(_list(**(_LIST_BASE | {"org": "beta"})))
    await _counted(_list(**(_LIST_BASE | {"namespace": "other"})))
    assert len(query._list_counts_cache) == 3
    others: tuple[dict[str, Any], ...] = ({}, {"org": "beta"}, {"namespace": "other"})
    assert len({facts._traverse_key(_walk(**kw)) for kw in others}) == 3
