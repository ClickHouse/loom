"""How a memory search under an audience counts the memories of the caller's namespaces
the audience cut (`audience_count`): the fact leg of their main vector search is read
beside the home legs in the home search's mode, under a query tag and with notes of its
own and none of the search's counters, each memory ranked at or above the main pool's
`top_k`-th hit is counted once under `audience`, none enters the pool, and a read that
fails, fails open in part, runs past the wait once the pool is ranked or finds the pool
short of a slot for each statement it sends at once leaves the page served and marks the
tally, as cut namespaces past the cap do, and as a row of one user in a namespace the
search reads does, which no count covers. Only a search's first pass over its fan-out
counts. The op's memory leg reads searched when the search counted its fan-out whole, and
partly searched for the audience otherwise. The fact statement of a cut namespace records
nothing in the request's vector report, so the op's coverage names the vector method of
the namespaces the audience reads alone, and a cut namespace ranked by its scan in place
of its graph is counted as any other. Under an assistant answer's token the answer's cut
is read the same way and counted into the answer alone, never into the search's tally; a
count of it that is not sent, fails or runs past the wait counts and marks nothing, and
a search under `entity_type` reads none of it. Beside it, a memory of the search's
shadows whose label set names a namespace of that cut, judged for the asker, is counted
into the answer alone under `label`, and none is when a gate check of that judgment
cannot verify or the label state cannot be read. That count runs apart from the request: a
cut whose label set carries items leaves the op's reply, its coverage block and per-item
entry, and what the request noted as they were without it, and one whose check could not
verify counts nothing and leaves the answer verified.

A defect these fail on: a cut memory served or pooled, one ranked below the page counted,
a cut read scored in another mode than the pool, a memory counted once per matching
chunk, a short pool that counts less than it read, the cut namespaces' reads reported as
the search's own work, recorded in its vector report or named in its `degraded`, a search
for no audience naming fewer namespaces than it read, a read that failed open counted as
whole or named in `degraded` by a private class, a slow read the page waits for without
end, a pool check that reserves one slot for a namespace that sends two statements, a
re-read pass that reads them again, a failed or unsent count that fails the page or
leaves the leg reading as counted, a failed label count that drops the cut's count or the
reverse, cut namespaces past the cap or a memory of one user
dropped without a mark, a deleted memory of one user or one the search would not serve
marking it, or a parked page or a scope that counted nothing reading as counted."""

from __future__ import annotations

import asyncio
import functools
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import context, fail_closed, namespace_labels, reach
from server.auth.fanout import AudienceCut, Fanout
from server.core import label_scope, per_item_scope, request_work
from server.core.ch import current_query_tag, query_tag
from server.core.label_scope import LabelScope
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.core.vectors.index import domain as vi
from server.knowledge.app import coverage_tally, vector_index_read
from server.llm.embedding_route import Reads
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
from server.memory.app import retrieval
from server.memory.app.retrieval import memory_vector_leg
from server.memory.app.search import audience_count, handler, vector_legs
from server.memory.app.search.context import SearchContext
from server.memory.app.search.scope import _SearchRun, _settle_namespaces
from server.memory.domain.query_planner import MemorySearchPlan
from server.memory.domain.search_types import SearchHit, SearchQuery
from server.memory.store import embeddings
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, run
from tests.unit.memory_search_fakes import install_search_fakes
from tests.unit.test_knowledge_audience_count import ANSWER_TOKEN, CUT_SHADOW, GROUP, ItemSets
from tests.unit.test_memory_vector_leg_plan import _CH as _FactLegCH
from tests.unit.test_memory_vector_leg_plan import NS as GRAPH_NS
from tests.unit.test_memory_vector_leg_plan import world as world  # the fixture


async def _no_ceiling(*_args: Any) -> None:
    """The scope ceiling's check, serving every search."""


def _hit(key: str, score: float) -> SearchHit:
    return SearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=key,
        distance=1.0 - score,
        rank_score=score,
    )


def _ctx(*, top_k: int = 2, planes: tuple[str, ...] = ("fact", "chunk")) -> SearchContext:
    return SearchContext(
        input=MemorySearchInput(org="acme", namespace="k", agent="a", query="renewal", top_k=top_k),
        search_budget=None,  # type: ignore[arg-type]
        embedder=SimpleNamespace(model_name="m"),  # type: ignore[arg-type]
        llm_free=True,
        obs_date=None,
        parsed_intent=None,
        resolved_dates=[],
        chronological_intent="",
        recency_intent=False,
        preference_attribute="",
        llm_query_entities=[],
        sub_queries=[],
        query_shape="simple",
        stated_value_update=False,
        parser_derived_intent=None,
        temporal_diff_spec=None,
        query_vec=[0.1] * 4,
        search_plan=MemorySearchPlan(
            search_mode="rrf",
            hyde=False,
            include_top_n_unmatched=0,
            rerank="",
            planes=list(planes),
        ),
        namespaces=["k"],
        effective_entity_filter=[],
        query_anchor_iso="",
        pool_top_k=10,
        endpoint="",
        prompt_template="",
        reads=Reads.of("acme", ("k",)),
        actual_work={"vector_queries": 0},
    )


HITS = {
    "k": [_hit("k1", 0.9), _hit("k2", 0.7), _hit("k3", 0.2)],
    "s": [_hit("s1", 0.95), _hit("s2", 0.7), _hit("s3", 0.5)],
    "j": [_hit("j1", 0.8)],
}


@pytest.fixture(autouse=True)
def user_rows(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """A request under an audience, whose namespaces hold no row of one user; the
    namespaces each presence read asked about."""
    asked: list[list[str]] = []

    async def holds_user_rows(
        org: str, labels: list[LabelScope], statuses: Any, *, ch: Any = None
    ) -> bool:
        asked.append([ns for label in labels for ns in label.targets or ()])
        return False

    monkeypatch.setattr(audience_count.reach, "narrowed", lambda: True)
    monkeypatch.setattr(audience_count.embeddings, "holds_user_rows", holds_user_rows)
    return asked


@pytest.fixture
def legs(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Each namespace's main vector search, as `retrieval.vector_search` is asked for it,
    with the planes it reads."""
    asked: dict[str, list[str]] = {}

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        asked[q.namespace] = list(q.execution_planes)
        return list(HITS[q.namespace])

    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    return asked


async def _counted(ctx: SearchContext, cut: AudienceCut) -> coverage_tally.Tally:
    with coverage_tally.collect() as tally:
        audience_count.launch(ctx, ["k"], cut)
        await vector_legs._run_vector_legs(ctx, None)
        await audience_count.count(ctx)
    return tally


async def test_the_cut_memories_ahead_of_the_page_are_counted_and_never_pooled(
    legs: dict[str, list[str]], user_rows: list[list[str]]
) -> None:
    ctx = _ctx(top_k=2)
    tally = await _counted(ctx, AudienceCut(("s", "j")))
    assert legs == {"k": ["fact", "chunk"], "s": ["fact"], "j": ["fact"]}, "the fact leg alone"
    assert [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"]
    # The second hit of the pool scores 0.7: s1, s2 and j1 rank at or above it, s3 below.
    assert tally.withheld == {"audience": {("s", "s1"), ("s", "s2"), ("j", "j1")}}
    assert ctx.actual_work["vector_queries"] == 1, "the cut namespaces' reads are not the search's"
    assert user_rows == [["k", "s", "j"]], "the served and the cut namespaces"
    assert not tally.audience_uncounted


def _withheld_world(
    monkeypatch: pytest.MonkeyPatch, ns: str = "k"
) -> tuple[LabelScope, list[SearchQuery]]:
    """`ns`'s label scope, whose shadow holds a set the audience withheld, and each read of
    rows of that set alone, which finds two memories."""
    shadow = f"{ns}~derived"
    scope = LabelScope(targets=(ns,), shadows={shadow: (5,)}, withhold={shadow: (7,)})
    reads: list[SearchQuery] = []

    async def scope_of(org: str, targets: Any) -> LabelScope:
        return scope if list(targets) == [ns] else LabelScope(targets=tuple(targets))

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        if q.label is not None and q.label.shadows_only:
            reads.append(q)
            return [_hit("w1", 0.8), _hit("w2", 0.1)]
        return list(HITS[q.namespace])

    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    return scope, reads


async def test_the_rows_withheld_for_their_label_are_counted_by_their_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rows of a namespace's shadow the audience withheld for their label are read
    beside the home legs, alone, and those ranked at or above the pool's `top_k`-th hit
    counted under `label` by their shadow, which settles the shadow a read left out.
    Fails when they are read under the request's own scope, with the Postgres overlay or
    into the request's report, pooled, counted under `audience` or by their target, or
    leave the answer reading uncounted."""
    scope, reads = _withheld_world(monkeypatch)
    ctx = _ctx(top_k=2)
    ctx.overlays = {"k": object()}  # type: ignore[dict-item]
    with coverage_tally.collect() as tally:
        tally.labels_taken.add("k~derived")
        audience_count.launch(ctx, ["k"], AudienceCut())
        await vector_legs._run_vector_legs(ctx, None)
        await audience_count.count(ctx)
    [read] = reads
    assert read.label == label_scope.withheld_scope(scope) and read.namespace == "k"
    assert read.overlay is None and not read.reports_vector_leg
    assert read.execution_planes == ["fact"]
    assert [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"]
    # The pool's second hit scores 0.7: w1 ranks above it, w2 below.
    assert tally.counts() == {"label": 1} and tally.withheld["label"] == {("k~derived", "w1")}
    assert not tally.audience_uncounted


async def test_the_shadow_of_a_cut_namespace_is_counted_beside_it_under_its_own_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rows the audience withheld for their label in the shadow of a namespace it cut
    are read beside that namespace's own read, in a count of their own that asks the pool
    for a slot for each of its statements once the scopes are loaded, as the presence and
    cut reads ask for theirs. Fails when the shadow of a cut namespace goes uncounted, a
    memory is counted under both `audience` and `label`, a check asks for the slots of the
    other count's reads, or a count asks before the scopes it awaits are loaded."""
    scope, reads = _withheld_world(monkeypatch, "s")
    world_scope = label_scope.scope
    events: list[tuple[str, Any]] = []

    async def scope_of(org: str, targets: Any) -> LabelScope:
        found = await world_scope(org, targets)
        events.append(("loaded", tuple(targets)))
        return found

    def room(slots: int) -> bool:
        events.append(("room", slots))
        return True

    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(audience_count, "pool_has_room", room)
    ctx = _ctx(top_k=2)
    with coverage_tally.collect() as tally:
        tally.labels_taken.add("s~derived")
        audience_count.launch(ctx, ["k"], AudienceCut(("s",)))
        await vector_legs._run_vector_legs(ctx, None)
        await audience_count.count(ctx)
    [read] = reads
    assert read.label == label_scope.withheld_scope(scope) and read.namespace == "s"
    # The pool's second hit scores 0.7: s1, s2 and w1 rank at or above it.
    assert tally.withheld == {
        "audience": {("s", "s1"), ("s", "s2")},
        "label": {("s~derived", "w1")},
    }
    # Both scopes load first; then the presence and cut reads ask together, the label read
    # apart.
    assert sorted(events[:2]) == [("loaded", ("k",)), ("loaded", ("s",))], events
    assert sorted(events[2:]) == [("room", 1), ("room", 1 + 1)], events
    assert not tally.audience_uncounted


def _asking() -> str:
    """The name of the coroutine of the task that asks."""
    task = asyncio.current_task()
    return getattr(task.get_coro() if task else None, "__name__", "")


async def test_the_label_scopes_of_a_count_load_once_under_its_step(
    monkeypatch: pytest.MonkeyPatch, legs: dict[str, list[str]]
) -> None:
    """Fails when the count loads the label scopes of the namespaces it reads under the
    request's own step, whose work it would be charged to, outside the block that stops
    their statements when the count is cancelled, or once for each of the two reads that
    take them."""
    from server.core import ch

    loads: list[tuple[str, str, bool]] = []

    async def scope_of(org: str, targets: Any) -> LabelScope:
        [ns] = targets
        loads.append((ns, current_query_tag(), ch._stops_when_cut_var.get()))
        return LabelScope(targets=tuple(targets))

    monkeypatch.setattr(label_scope, "scope", scope_of)
    with query_tag("memory.search req-1"):
        await _counted(_ctx(), AudienceCut(("s",)))
    step = ("memory.search req-1 audience_count", True)
    assert sorted(loads) == [("k", *step), ("s", *step)]


async def test_a_scope_load_past_the_wait_stops_and_leaves_both_counts_uncounted(
    monkeypatch: pytest.MonkeyPatch, legs: dict[str, list[str]]
) -> None:
    """The label scopes both counts of the fan-out await load in a task of their own,
    which the pool waits for no longer than for the counts: past `COUNT_WAIT_S` each count
    ends uncounted, the page is served, and the load is stopped. Fails when the count
    waits for the load without end, or leaves it running once both counts ended."""
    stopped = asyncio.Event()

    async def scope_of(org: str, targets: Any) -> LabelScope:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.set()
            raise
        raise AssertionError("never loaded")

    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(coverage_tally, "COUNT_WAIT_S", 0.01)
    degradations.begin()
    ctx = _ctx()
    tally = await _counted(ctx, AudienceCut(("s",)))
    assert [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"] and "s" not in legs
    assert tally.audience_uncounted and tally.counts() == {}
    assert degradations.current() == ["memory.search: audience_uncounted (TimeoutError)"]
    counts = ctx.audience_count
    assert counts is not None and counts.loaded is not None
    await asyncio.wait_for(stopped.wait(), 1)
    assert counts.cut is not None and counts.cut.cancelled()
    assert counts.labelled is not None and counts.labelled.cancelled()
    await asyncio.wait([counts.loaded], timeout=1)
    assert counts.loaded.cancelled()


async def test_a_label_count_not_sent_leaves_its_shadow_uncounted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a label count sent into a full pool, or one that fails, leaves the
    shadow a read left out reading counted."""
    _, reads = _withheld_world(monkeypatch)
    # Room for the presence read, none for the label read.
    monkeypatch.setattr(audience_count, "pool_has_room", lambda slots: _asking() == "_reads")
    degradations.begin()
    ctx = _ctx()
    with coverage_tally.collect() as tally:
        tally.labels_taken.add("k~derived")
        audience_count.launch(ctx, ["k"], AudienceCut())
        await audience_count.count(ctx)
    assert reads == [] and tally.audience_uncounted and tally.counts() == {}
    assert any(n.startswith("memory.search: audience_uncounted") for n in degradations.current())

    async def fails(q: SearchQuery) -> list[SearchHit]:
        raise ConnectionError("store down")

    monkeypatch.setattr(audience_count, "pool_has_room", lambda slots: True)
    monkeypatch.setattr(retrieval, "vector_search", fails)
    ctx = _ctx()
    with coverage_tally.collect() as tally:
        tally.labels_taken.add("k~derived")
        audience_count.launch(ctx, ["k"], AudienceCut())
        await audience_count.count(ctx)
    assert tally.audience_uncounted and tally.counts() == {}


@pytest.mark.parametrize(
    ("broken", "slow", "counted"),
    [
        ("label", False, {"audience": {("s", "s1"), ("s", "s2")}}),
        ("label", True, {"audience": {("s", "s1"), ("s", "s2")}}),
        ("cut", False, {"label": {("k~derived", "w1")}}),
    ],
)
async def test_the_cut_and_the_label_counts_stand_apart(
    monkeypatch: pytest.MonkeyPatch, broken: str, slow: bool, counted: dict[str, Any]
) -> None:
    """Fails when a read of the rows withheld for their label that fails or runs past the
    wait drops the count of the namespaces the audience cut beside it, or a cut read that
    fails drops the label count: each is a count of its own, and the one left uncounted
    marks the tally."""
    _withheld_world(monkeypatch)
    stopped = asyncio.Event()

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        labelled = q.label is not None and q.label.shadows_only
        failing = labelled if broken == "label" else q.namespace == "s"
        if failing:
            if slow:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    stopped.set()
                    raise
            raise ConnectionError("store down")
        return [_hit("w1", 0.8), _hit("w2", 0.1)] if labelled else list(HITS[q.namespace])

    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    monkeypatch.setattr(coverage_tally, "COUNT_WAIT_S", 0.05)
    degradations.begin()
    ctx = _ctx(top_k=2)
    with coverage_tally.collect() as tally:
        tally.labels_taken.add("k~derived")
        audience_count.launch(ctx, ["k"], AudienceCut(("s",)))
        await vector_legs._run_vector_legs(ctx, None)
        await audience_count.count(ctx)
    assert stopped.is_set() is slow
    # The pool's second hit scores 0.7: s1, s2 and w1 rank at or above it.
    assert tally.withheld == counted and tally.audience_uncounted
    reason = "TimeoutError" if slow else "ConnectionError"
    assert degradations.current() == [f"memory.search: audience_uncounted ({reason})"]


async def test_a_memory_of_one_user_marks_the_tally_and_keeps_the_count(
    monkeypatch: pytest.MonkeyPatch, legs: dict[str, list[str]]
) -> None:
    """A read for an audience serves the rows of no user and no count covers them: a
    namespace the search reads that holds one marks the tally, with no note, since
    nothing failed. The count of the cut namespaces stands; nothing cut, the namespaces
    the search serves are still asked."""

    async def holds_user_rows(
        org: str, labels: list[LabelScope], statuses: Any, *, ch: Any = None
    ) -> bool:
        return True

    monkeypatch.setattr(audience_count.embeddings, "holds_user_rows", holds_user_rows)
    degradations.begin()
    tally = await _counted(_ctx(top_k=2), AudienceCut(("s",)))
    assert tally.audience_uncounted and tally.counts() == {"audience": 2}
    assert degradations.current() == []
    tally = await _counted(_ctx(top_k=2), AudienceCut())
    assert tally.audience_uncounted and tally.counts() == {}


async def test_the_presence_read_asks_for_the_statuses_the_search_serves(
    monkeypatch: pytest.MonkeyPatch, legs: dict[str, list[str]]
) -> None:
    """A row of one user only the search's own flags would serve costs the audience
    nothing: the presence read asks for the statuses those flags serve."""
    asked: list[tuple[str, ...]] = []

    async def holds_user_rows(
        org: str, labels: list[LabelScope], statuses: Any, *, ch: Any = None
    ) -> bool:
        asked.append(tuple(statuses))
        return False

    monkeypatch.setattr(audience_count.embeddings, "holds_user_rows", holds_user_rows)
    ctx = _ctx()
    await _counted(ctx, AudienceCut(("s",)))
    proposed = replace(ctx, input=ctx.input.model_copy(update={"include_proposed": True}))
    await _counted(proposed, AudienceCut(("s",)))
    assert asked == [("active", "conflicted"), ("active", "conflicted", "proposed")]


async def test_the_cut_reads_run_under_a_query_tag_of_their_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tags: dict[str, str] = {}

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        tags[q.namespace] = current_query_tag()
        return list(HITS[q.namespace])

    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    # the request's tag stays first, so the request's work counts the statements
    with query_tag("memory.search req-1"):
        await _counted(_ctx(), AudienceCut(("s",)))
    assert (tags["k"], tags["s"]) == ("memory.search req-1", "memory.search req-1 audience_count")


async def test_the_cut_reads_score_as_the_pool_does_under_rrf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default plan fuses by reciprocal rank, each namespace's leg scoring its own
    memories by their ranks there. A cut read scored as `semantic` would keep the cosine,
    far above any such score, and count every memory it read; scored by its ranks, the
    third memory of the cut namespace falls below the pool's second."""
    from server.memory.app.retrieval.fusion import _rerank_fact_pool
    from server.memory.app.retrieval.search import _apply_plane_mask

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        q = _apply_plane_mask(q)
        return _rerank_fact_pool(list(HITS[q.namespace]), q)

    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    ctx = _ctx(top_k=2, planes=("fact", "chunk", "lexical"))
    tally = await _counted(ctx, AudienceCut(("s",)))
    assert [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"]
    assert ctx.all_hits[1].rank_score < 0.1, "the pool is scored by reciprocal rank"
    assert tally.withheld == {"audience": {("s", "s1"), ("s", "s2")}}


@pytest.mark.parametrize(
    ("mode", "planes"),
    [
        ("rrf", ["fact", "chunk", "lexical"]),
        ("hybrid", ["record", "fact", "chunk", "lexical", "unmatched"]),
        ("graph", ["fact", "graph", "chunk"]),
        ("temporal", ["record", "fact", "temporal", "chunk"]),
        ("rrf", ["fact", "chunk"]),
        ("rrf", []),
    ],
)
def test_the_cut_reads_keep_the_home_mode_and_read_no_chunk_or_record(
    mode: str, planes: list[str]
) -> None:
    from server.memory.app.retrieval.search import _apply_plane_mask

    def scored(mask: list[str]) -> Any:
        q = SearchQuery("acme", "s", "shared", "a", "m", [0.1], 5, search_mode=mode)
        return _apply_plane_mask(replace(q, execution_planes=mask)).search_mode

    side = audience_count._side_planes(planes)
    assert scored(side) == scored(planes)
    assert side[0] == "fact" and not {"chunk", "record", "unmatched"} & set(side)


async def test_a_pool_shorter_than_the_page_counts_every_cut_memory(
    legs: dict[str, list[str]],
) -> None:
    tally = await _counted(_ctx(top_k=5), AudienceCut(("s",)))
    assert tally.counts() == {"audience": 3}


async def test_cut_namespaces_past_the_cap_mark_the_tally(legs: dict[str, list[str]]) -> None:
    tally = await _counted(_ctx(top_k=2), AudienceCut(("s",), uncounted=True))
    assert "s" in legs and tally.counts() == {"audience": 2} and tally.audience_uncounted


async def test_nothing_is_read_without_an_audience_a_tally_a_fan_out_or_a_first_pass(
    monkeypatch: pytest.MonkeyPatch, legs: dict[str, list[str]], user_rows: list[list[str]]
) -> None:
    ctx = _ctx()
    assert audience_count.launch(ctx, ["k"], AudienceCut(("s",))) == []
    with coverage_tally.collect() as tally:
        assert audience_count.launch(ctx, ["k"], None) == []
        for later in ({"_pass_depth": 1}, {"_merged_into_parent": True}):
            again = _ctx()
            again.input = again.input.model_copy(update=later)
            assert audience_count.launch(again, ["k"], AudienceCut(("s",), uncounted=True)) == []
        monkeypatch.setattr(audience_count.reach, "narrowed", lambda: False)
        assert audience_count.launch(ctx, ["k"], AudienceCut()) == []
        await audience_count.count(ctx)
    assert legs == {} and user_rows == [] and ctx.audience_count is None
    assert tally.counts() == {} and not tally.audience_uncounted


async def test_a_full_pool_sends_nothing_and_marks_the_tally(
    monkeypatch: pytest.MonkeyPatch, legs: dict[str, list[str]]
) -> None:
    monkeypatch.setattr(audience_count, "pool_has_room", lambda slots: False)
    degradations.begin()
    ctx = _ctx()
    tally = await _counted(ctx, AudienceCut(("s",)))
    assert "s" not in legs and [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"]
    assert tally.audience_uncounted and tally.counts() == {}
    assert any(n.startswith("memory.search: audience_uncounted") for n in degradations.current())


@pytest.mark.parametrize(
    ("mode", "planes", "slots"),
    [
        ("rrf", ("fact", "chunk", "lexical"), 3),
        ("hybrid", ("fact", "chunk", "lexical"), 5),
        ("bm25_hybrid", (), 5),
        ("hybrid", ("fact", "chunk"), 3),
    ],
)
async def test_the_pool_check_reserves_a_slot_for_each_statement_sent_at_once(
    monkeypatch: pytest.MonkeyPatch,
    legs: dict[str, list[str]],
    mode: str,
    planes: tuple[str, ...],
    slots: int,
) -> None:
    """A mode that fuses no lexical rank into the fact statement sends the lexical recall
    statement beside it when the side mask keeps `lexical`: two slots a namespace, and one
    for the presence read of the rows of one user."""
    asked: list[int] = []
    monkeypatch.setattr(audience_count, "pool_has_room", lambda n: asked.append(n) or True)
    ctx = _ctx(planes=planes)
    ctx.input = ctx.input.model_copy(update={"search_mode": mode})
    with coverage_tally.collect():
        audience_count.launch(ctx, ["k"], AudienceCut(("s", "j")))
        await audience_count.count(ctx)
    assert asked == [slots]


async def test_a_read_still_running_after_the_wait_is_stopped_and_marks_the_tally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pool waits `COUNT_WAIT_S` at most once it is ranked: the read still running
    then is cancelled, which stops its statements, and the page is served."""
    stopped = asyncio.Event()

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        if q.namespace == "s":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.set()
                raise
        return list(HITS[q.namespace])

    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    monkeypatch.setattr(coverage_tally, "COUNT_WAIT_S", 0.01)
    degradations.begin()
    ctx = _ctx()
    tally = await _counted(ctx, AudienceCut(("s",)))
    assert stopped.is_set() and [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"]
    assert tally.audience_uncounted and tally.counts() == {}
    assert degradations.current() == ["memory.search: audience_uncounted (TimeoutError)"]


async def test_a_failed_count_leaves_the_page_served_and_marks_the_tally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        if q.namespace == "s":
            raise ConnectionError("store down")
        return list(HITS[q.namespace])

    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    degradations.begin()
    ctx = _ctx()
    tally = await _counted(ctx, AudienceCut(("s",)))
    assert [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"]
    assert tally.audience_uncounted and tally.counts() == {}
    assert any(n.startswith("memory.search: audience_uncounted") for n in degradations.current())


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (
            Exception("Code: 10. DB::Exception: Not found column vec in block, size = 0"),
            "Exception",
        ),
        ("memory.search: reinforcement_unread", "part of the read failed open"),
    ],
)
async def test_a_read_that_fails_open_is_not_counted_and_keeps_its_notes(
    monkeypatch: pytest.MonkeyPatch, failure: Exception | str, reason: str
) -> None:
    """The fresh-part error the home legs fail open on fails the count, and a part of
    the read that failed open marks it too: neither counts a namespace as holding
    nothing, and no note of the side read reaches the answer but the mark's, which names
    a part that failed open by what it did."""

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        if q.namespace == "s":
            if isinstance(failure, Exception):
                raise failure
            degradations.partial(*failure.split(": "), "replica down")
        return list(HITS[q.namespace])

    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    degradations.begin()
    ctx = _ctx()
    tally = await _counted(ctx, AudienceCut(("s",)))
    assert [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"]
    assert tally.audience_uncounted and tally.counts() == {}
    assert degradations.current() == [f"memory.search: audience_uncounted ({reason})"]


async def test_the_search_notes_the_cut_namespaces_of_its_fan_out() -> None:
    async def resolved() -> Fanout:
        return Fanout(
            org="acme", namespaces=("k", "p"), cap=8, audience_cut=AudienceCut(("j", "s"))
        )

    run = _SearchRun(
        rerank_override="",
        rerank_cfg_task=None,
        calibration_task=asyncio.ensure_future(asyncio.sleep(0)),
        fanout_task=asyncio.ensure_future(resolved()),
    )
    async with run:
        await _settle_namespaces(_ctx().input, run, {})
    assert run.namespaces == ["k", "p"] and run.audience_cut == AudienceCut(("j", "s"))
    alone = _SearchRun(
        rerank_override="",
        rerank_cfg_task=None,
        calibration_task=asyncio.ensure_future(asyncio.sleep(0)),
        fanout_task=None,
    )
    async with alone:
        await _settle_namespaces(_ctx().input, alone, {})
    assert alone.audience_cut is None, "a search of no fan-out counts nothing"


@pytest.mark.parametrize(
    ("scope", "settled", "uncounted", "cut", "state"),
    [
        ("all_mine", True, False, True, "searched"),
        ("all_mine", True, True, True, "partial"),
        ("all_mine", True, True, False, "partial"),
        ("all_mine", False, False, True, "partial"),
        ("this", True, False, True, "partial"),
        ("this", True, False, False, "searched"),
    ],
)
def test_the_memory_leg_reads_searched_only_when_its_fan_out_was_counted(
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
    settled: bool,
    uncounted: bool,
    cut: bool,
    state: str,
) -> None:
    """A search over the fan-out counted what the audience cost it, and reads partly
    searched when part of that went uncounted, whether or not the request lost a
    namespace; a parked page (no settled input) or a scope that counts nothing reads so
    when the request lost one."""
    from server.memory.app.search.request import _settle_scope

    monkeypatch.setattr(handler.reach, "audience_cut", lambda: cut)
    monkeypatch.setattr(handler.reach, "narrowed", lambda: True)
    asked = MemorySearchInput(org="acme", namespace="k", query="q", namespace_scope=scope)
    out = MemorySearchOutput(results=[], embedding_model="m")
    if settled:
        out._settled_input = _settle_scope(asked)
    tally = coverage_tally.Tally(uncounted=uncounted)
    tally.withheld["audience"] = {("s", "s1"), ("s", "s2")}
    cov = handler._coverage(asked, out, tally, vector_index_read.Report())
    [leg] = cov.legs
    assert leg.state == state
    assert cov.withheld == {"audience": 2} and cov.complete is False
    assert "2" not in cov.summary and "audience" not in cov.summary


# A fan-out of four namespaces the caller reads, each with the memories its fact leg finds.
FOUND = {
    "team": [_hit("t1", 0.9), _hit("t2", 0.7)],
    "plans": [_hit("p1", 0.6)],
    "sealed": [_hit("x1", 0.95)],
    "vault": [_hit("v1", 0.8)],
}


async def _answered(
    monkeypatch: pytest.MonkeyPatch,
    read: tuple[str, ...],
    cut: AudienceCut,
    *,
    cut_skip: str | None = None,
) -> MemorySearchOutput:
    """memory.search's answer to an `all_mine` search whose fan-out reads `read` and
    whose audience cut `cut`: the op's own tally, vector report and coverage around a
    pass that launches the count, runs the main legs and joins the count, in the order
    of `_search_pass`. Each fact statement is recorded as
    `retrieval.search._fact_rows_task` records it, in the request's report unless its
    query says not to, a cut namespace's as ranked by its scan for `cut_skip`."""
    from server.memory.app.search.request import _settle_scope

    asked = MemorySearchInput(
        org="acme",
        namespace=read[0],
        agent="a",
        query="renewal",
        top_k=2,
        namespace_scope="all_mine",
        coverage="full",
    )

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        if q.reports_vector_leg:
            skipped = cut_skip if q.namespace in cut.names else None
            plan = vector_index_read.LegPlan(q.namespace, "codes_first", skipped)
            leg = memory_vector_leg.MemoryLegPlan(plan, "codes_first", scope=q.scope)
            memory_vector_leg.record(leg)
        return list(FOUND[q.namespace])

    async def search(input: MemorySearchInput) -> MemorySearchOutput:
        ctx = _ctx()
        ctx.input, ctx.namespaces = input, list(read)
        audience_count.launch(ctx, ctx.namespaces, cut)
        await vector_legs._run_vector_legs(ctx, None)
        await audience_count.count(ctx)
        out = MemorySearchOutput(results=ctx.all_hits[: input.top_k], embedding_model="m")
        out._settled_input = _settle_scope(input)
        return out

    async def no_visibility(org: str, namespaces: list[str]) -> dict[str, str]:
        return {}

    async def not_ended(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    monkeypatch.setattr(vector_legs.namespace_visibility, "visibility_map", no_visibility)
    monkeypatch.setattr(handler, "_memory_search", search)
    monkeypatch.setattr(handler.scan_ceiling, "refuse_search", _no_ceiling)
    monkeypatch.setattr(handler.serve_line, "mark_ended", not_ended)
    degradations.begin()
    return await handler.handle_memory_search_op(asked)


def _vector(out: MemorySearchOutput) -> list[dict[str, Any]]:
    """The `vector` list of the answer's memory leg, as the wire carries it."""
    assert out.coverage is not None
    [leg] = out.coverage.legs
    return [entry.model_dump() for entry in leg.vector or []]


@pytest.mark.parametrize("cut_skip", [None, vi.SKIP_FAILED])
async def test_coverage_names_the_vector_method_of_the_namespaces_the_audience_reads(
    monkeypatch: pytest.MonkeyPatch, cut_skip: str | None
) -> None:
    """The audience reads `team` and `plans` of the caller's four namespaces. The memory
    leg's `vector` names those two, the coverage names neither of the others, and both
    cut memories that rank at or above the page's last hit are counted, whether the cut
    namespaces were ranked by their method or by their scan in place of a graph."""
    out = await _answered(
        monkeypatch, ("team", "plans"), AudienceCut(("sealed", "vault")), cut_skip=cut_skip
    )
    assert [h.memory_key for h in out.results] == ["t1", "t2"]
    assert _vector(out) == [
        {"namespace": "plans", "method": "codes_first"},
        {"namespace": "team", "method": "codes_first"},
    ]
    coverage = out.coverage
    assert coverage is not None
    said = json.dumps(coverage.model_dump(mode="json"))
    assert "sealed" not in said and "vault" not in said
    assert coverage.withheld == {"audience": 2} and coverage.complete is False
    assert [(leg.state, leg.reason) for leg in coverage.legs] == [("searched", None)]
    assert degradations.current() == []


async def test_a_search_for_no_audience_names_every_namespace_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audience_count.reach, "narrowed", lambda: False)
    out = await _answered(monkeypatch, ("team", "plans", "sealed", "vault"), AudienceCut())
    assert [entry["namespace"] for entry in _vector(out)] == ["plans", "sealed", "team", "vault"]
    assert out.coverage is not None and out.coverage.withheld == {}


async def test_the_fact_leg_of_a_cut_namespace_whose_graph_read_fails_reports_nothing(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count's read over the fact leg itself (`retrieval.vector_search`), of a cut
    namespace whose graph serves and whose graph read fails: the scan answers its rows,
    and neither the request's report nor its notes say how the namespace was ranked."""
    from server.memory.app.retrieval import search as fact_leg

    row = {"memory_key": "deploy_window", "memory_type": "preference", "content_excerpt": "x"}
    ch = _FactLegCH(rows=[[{**row, "distance": 0.2, "rank_score": 0.8}]])
    monkeypatch.setattr(fact_leg, "_default_client", lambda: ch)
    world["fail"] = TimeoutError("past the limit")
    nested = _ctx(planes=("fact",))
    # The request names its key axis: the automatic choice probes the namespace's keys,
    # a read the fake would answer with the row before the fact statement asks for it.
    # It names the shared scope too: under the default private scope the statement
    # carries the agent term, `plan_leg` weighs it with a count the fake answers 0, and
    # the scan ranks the namespace as `filtered` with no graph read for the case to fail.
    nested.input = nested.input.model_copy(update={"scope": "shared", "key_axis": False})
    with vector_index_read.reporting() as report, degradations.scoped() as notes:
        namespace, hits = await audience_count._read(nested, GRAPH_NS)
    assert len(world["reads"]) == 1, "the graph was read, and the read failed"
    assert (namespace, [h.memory_key for h in hits]) == (GRAPH_NS, ["deploy_window"])
    assert report.ranked == {} and report.skipped == {} and notes == []


def test_memory_search_reports_the_cut_of_the_label_scope_its_hits_are_labelled_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.search labels its hits outside the count its coverage reads: a
    label scope whose sets name a namespace the audience cut costs rows no read counts, so
    the memory leg of a first page over the fan-out reads partly searched for the
    audience."""
    from server.auth import audience_label, reach
    from server.core import label_scope
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.app.search.request import _settle_scope

    asked = MemorySearchInput(org="acme", namespace="team", query="q", namespace_scope="all_mine")
    hit = _MemorySearchHit(
        memory_key="k1", memory_type="semantic", content_excerpt="k1", distance=0.1, similarity=0.9
    )
    hit._row_identity = ("writer", "-", "-")

    async def search(input: MemorySearchInput) -> MemorySearchOutput:
        out = MemorySearchOutput(results=[hit], embedding_model="m")
        out._settled_input = _settle_scope(asked)
        return out

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        # As `request_scope` notes a scope whose label sets name a namespace the audience cut.
        reach.note_uncounted()
        return label_scope.LabelScope(targets=tuple(sorted(targets)))

    async def labels(org: str, namespaces: Any) -> dict[str, str]:
        return dict.fromkeys(namespaces, "internal")

    async def not_ended(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(handler, "_memory_search", search)
    monkeypatch.setattr(handler.scan_ceiling, "refuse_search", _no_ceiling)
    monkeypatch.setattr(handler.serve_line, "mark_ended", not_ended)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(audience_label, "audience_labels", labels)
    served = asyncio.run(handler.handle_memory_search_op(asked))
    assert hit.audience_label == "internal"
    assert served.coverage is not None
    [leg] = served.coverage.legs
    assert (leg.state, leg.reason) == ("partial", "audience")


@pytest.mark.parametrize(
    ("noted", "lost"), [("search", True), ("labels", True), ("another_leg", False)]
)
def test_a_loom_search_memory_leg_reads_partial_only_for_what_its_own_reads_cost(
    monkeypatch: pytest.MonkeyPatch, noted: str, lost: bool
) -> None:
    """Fails when the labelled rows the audience cut mark every leg of the request: the
    memory section counts its own reads, so a cut its search's label scope noted, or the
    scope its hits are labelled from, makes it partial and leaves the count around it
    unmarked, and one another leg's read noted while it ran does not."""
    from server.auth import audience_label, reach
    from server.core import label_scope
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.app.loom_search import fanout

    hit = _MemorySearchHit(
        memory_key="k1", memory_type="semantic", content_excerpt="k1", distance=0.1, similarity=0.9
    )
    hit._row_identity = ("writer", "-", "-")

    async def memory(input: MemorySearchInput, *, repo_namespace: str) -> MemorySearchOutput:
        if noted == "search":
            reach.note_uncounted()
        return MemorySearchOutput(results=[hit], embedding_model="m")

    async def kept(*args: Any) -> None:
        return None

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        # As `request_scope` notes a scope whose label sets name a namespace the audience cut.
        if noted == "labels":
            reach.note_uncounted()
        return label_scope.LabelScope(targets=tuple(sorted(targets)))

    async def labels(org: str, namespaces: Any) -> dict[str, str]:
        return dict.fromkeys(namespaces, "internal")

    monkeypatch.setattr(fanout, "memory_with_repo_decisions", memory)
    monkeypatch.setattr(fanout, "drop_off_line_search_hits", kept)
    sent = MemorySearchInput(org="acme", namespace="team", query="who owns billing")
    monkeypatch.setattr(fanout, "_memory_input", lambda plan: sent)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(audience_label, "audience_labels", labels)
    plan = SimpleNamespace(
        org="acme",
        namespace="team",
        named=None,
        namespaces=("team", "s"),
        namespace_scope="all_mine",
        instants=None,
        repo_namespace="",
        namespaces_skipped=[],
        input=SimpleNamespace(page="", include_scoped=False),
    )

    async def answer() -> tuple[coverage_tally.Tally, Any]:
        with coverage_tally.collect() as outer:
            if noted == "another_leg":
                reach.note_uncounted()
            return outer, await fanout._MemorySection().run(plan)  # type: ignore[arg-type]

    outer, result = asyncio.run(answer())
    assert hit.audience_label == "internal"
    assert result.audience_lost is lost
    assert outer.audience_uncounted is not lost


# The store's read itself: every test of the search reads it through a fake.
_holds_user_rows = embeddings.holds_user_rows
SERVED = ("active", "conflicted")


class _Recorder:
    """A ClickHouse client that keeps the statements it is sent and answers `row`."""

    def __init__(self, row: dict[str, Any] | None = None) -> None:
        self.row = row
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        self.sent.append((sql, params))
        return self.row


async def test_the_presence_read_asks_once_and_overstates_at_most() -> None:
    """One statement over the namespaces' scopes, without `FINAL`, stopping at the first
    row and reading live rows in the statuses asked; nothing is sent for no namespace."""
    ch = _Recorder()
    assert await _holds_user_rows("acme", [], SERVED, ch=ch) is False and ch.sent == []
    plain = [LabelScope(targets=(ns,)) for ns in ("k", "s")]
    assert await _holds_user_rows("acme", plain, SERVED, ch=ch) is False
    [(sql, params)] = ch.sent
    assert "FINAL" not in sql and sql.endswith("LIMIT 1") and "user_id != '-'" in sql
    assert "tombstoned_at IS NULL AND status IN {statuses:Array(String)}" in sql
    assert params == {"org": "acme", "u0_t0": "k", "u1_t0": "s", "statuses": list(SERVED)}
    assert await _holds_user_rows("acme", plain[:1], SERVED, ch=_Recorder({"held": 1})) is True


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_only_a_live_served_row_of_one_user_in_the_namespaces_asked_answers() -> None:
    ch = _Recorder()
    await _holds_user_rows("o", [LabelScope(targets=(ns,)) for ns in ("n", "m")], SERVED, ch=ch)
    [(sql, params)] = ch.sent

    def setup(*rows: tuple[str, str, str, str, str]) -> list[str]:
        return [
            *EMBEDDINGS,
            *(
                "INSERT INTO loom.memory_embeddings (org, namespace, user_id, memory_key, "
                "status, tombstoned_at, embedding, memory_key_embedding) "
                f"SELECT '{o}', '{n}', '{u}', 'k', '{status}', {tombstoned}, "
                "arrayWithConstant(3072, 0.5), arrayWithConstant(3072, 0.5)"
                for o, n, u, status, tombstoned in rows
            ),
        ]

    # Rows of no user in the namespaces, rows of one user elsewhere, and rows of one user
    # in them that the search would not serve: tombstoned, or in another status.
    elsewhere = [
        ("o", "n", "-", "active", "NULL"),
        ("o", "m", "-", "active", "NULL"),
        ("o", "other", "u1", "active", "NULL"),
        ("x", "n", "u1", "active", "NULL"),
        ("o", "n", "u1", "active", "now()"),
        ("o", "m", "u1", "superseded", "NULL"),
    ]
    assert run(setup(*elsewhere), sql, params) == []
    served = ("o", "m", "u1", "conflicted", "NULL")
    assert run(setup(*elsewhere, served), sql, params) == [{"held": 1}]


@pytest.fixture
def answer_cut(monkeypatch: pytest.MonkeyPatch) -> coverage_tally.AnswerCut:
    """An assistant answer's cut, `s` and `j`, held for requests made with its token,
    which the request here is."""
    monkeypatch.setattr(coverage_tally, "current_auth", lambda: SimpleNamespace(token_id="ans-1"))
    return coverage_tally.AnswerCut("acme", "ans-1", ("s", "j"))


async def _carried(
    ctx: SearchContext, held: coverage_tally.AnswerCut, cut: AudienceCut | None = None
) -> coverage_tally.Tally:
    with coverage_tally.carrying(held), coverage_tally.collect() as tally:
        audience_count.launch(ctx, ["k"], cut)
        await vector_legs._run_vector_legs(ctx, None)
        await audience_count.count(ctx)
    return tally


async def test_the_answers_cut_is_counted_into_the_answer_alone_and_never_pooled(
    legs: dict[str, list[str]], user_rows: list[list[str]], answer_cut: coverage_tally.AnswerCut
) -> None:
    """A search an answer's tool call makes reads only the answer's set, so its fan-out
    cuts nothing (`cut` None): the answer's cut is read beside the home legs, the fact
    leg alone, and the memories ranked at or above the pool's `top_k`-th hit are counted
    into the answer's cut, never into the search's tally, which reads as counted. Fails
    when a cut memory is pooled or counted where the search's reply would show it."""
    degradations.begin()
    ctx = _ctx(top_k=2)
    tally = await _carried(ctx, answer_cut)
    assert legs == {"k": ["fact", "chunk"], "s": ["fact"], "j": ["fact"]}
    assert [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"]
    # The pool's second hit scores 0.7: s1, s2 and j1 rank at or above it, s3 below.
    assert answer_cut.found == {("s", "s1"), ("s", "s2"), ("j", "j1")}
    assert tally.withheld == {} and not tally.audience_uncounted
    assert ctx.actual_work["vector_queries"] == 1 and user_rows == []
    assert degradations.current() == []


async def test_a_name_the_search_counts_as_its_own_cut_is_not_counted_again(
    legs: dict[str, list[str]], answer_cut: coverage_tally.AnswerCut
) -> None:
    """Fails when a namespace both the search's own fan-out and the answer's cut hold is
    read twice, or counted into the answer's cut when the search's reply counts it."""
    tally = await _carried(_ctx(top_k=2), answer_cut, AudienceCut(("s",)))
    assert tally.withheld == {"audience": {("s", "s1"), ("s", "s2")}}
    assert answer_cut.found == {("j", "j1")}


async def test_a_request_of_another_token_counts_nothing_of_the_answers_cut(
    monkeypatch: pytest.MonkeyPatch,
    legs: dict[str, list[str]],
    answer_cut: coverage_tally.AnswerCut,
) -> None:
    """Only a request made with the answer's own token, in its org, under its audience
    and an open tally reads its cut; any other reads none of it."""
    monkeypatch.setattr(coverage_tally, "current_auth", lambda: SimpleNamespace(token_id="x"))
    await _carried(_ctx(), answer_cut)
    assert list(legs) == ["k"] and answer_cut.found == set()
    monkeypatch.setattr(coverage_tally, "current_auth", lambda: SimpleNamespace(token_id="ans-1"))
    other = coverage_tally.AnswerCut("other-org", "ans-1", ("s",))
    await _carried(_ctx(), other)
    assert list(legs) == ["k"] and other.found == set()
    carried = functools.partial(coverage_tally.carried, besides=(), cap=10)
    with coverage_tally.carrying(answer_cut):
        assert carried("acme") == (), "no open tally"
        with coverage_tally.collect():
            assert carried("acme") == ("s", "j")
            assert carried("other-org") == (), "another org"
            assert coverage_tally.carried("acme", besides={"s"}, cap=10) == ("j",)
            assert coverage_tally.carried("acme", besides=(), cap=1) == ("s",), "the cap"
            monkeypatch.setattr(audience_count.reach, "narrowed", lambda: False)
            assert carried("acme") == (), "no audience"
    with coverage_tally.collect():
        assert carried("acme") == (), "no answer's cut held"


@pytest.mark.parametrize("broken", ["no_room", "fails", "slow"])
async def test_a_count_of_the_answers_cut_not_sent_or_not_finished_counts_and_marks_nothing(
    monkeypatch: pytest.MonkeyPatch, answer_cut: coverage_tally.AnswerCut, broken: str
) -> None:
    """A count of the answer's cut sent into a full pool is not sent, and one that fails or
    is still running after the wait is stopped: the page is served, nothing is counted,
    and neither the tally nor the request's notes say anything of it, so the search's
    reply reads as it would without the cut."""
    stopped = asyncio.Event()

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        if q.namespace != "k" and broken == "fails":
            raise ConnectionError("store down")
        if q.namespace != "k" and broken == "slow":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.set()
                raise
        return list(HITS[q.namespace])

    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    monkeypatch.setattr(audience_count, "pool_has_room", lambda slots: broken != "no_room")
    monkeypatch.setattr(coverage_tally, "COUNT_WAIT_S", 0.01)
    degradations.begin()
    ctx = _ctx(top_k=2)
    tally = await _carried(ctx, answer_cut)
    assert [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"]
    assert answer_cut.found == set() and tally.withheld == {}
    assert not tally.audience_uncounted and degradations.current() == []
    assert stopped.is_set() is (broken == "slow")


@pytest.mark.parametrize("own", [None, AudienceCut(("j",))], ids=["answer's cut", "both"])
async def test_a_search_under_entity_type_reads_none_of_the_answers_cut(
    legs: dict[str, list[str]],
    user_rows: list[list[str]],
    answer_cut: coverage_tally.AnswerCut,
    own: AudienceCut | None,
) -> None:
    """`entity_type` leaves the namespaces of an answer's cut unread, as it leaves those
    of the search's own cut (`own`): their types are not resolved, so an unfiltered count
    would overstate. The search's own cut marks the tally and the search's `degraded`;
    the answer's cut, which no reply names, counts and marks nothing. Fails when either is
    read under `entity_type`, when the answer's cut marks the search's tally or notes, or
    when the search's own cut goes uncounted without a mark."""
    degradations.begin()
    ctx = _ctx(top_k=2)
    ctx.input = ctx.input.model_copy(update={"entity_type": "person"})
    with coverage_tally.carrying(answer_cut), coverage_tally.collect() as tally:
        assert audience_count.launch(ctx, ["k"], own) == []
        await audience_count.count(ctx)
    assert legs == {} and user_rows == [] and ctx.audience_count is None
    assert answer_cut.found == set() and tally.withheld == {}
    assert tally.audience_uncounted is (own is not None)
    noted = ["memory.search: audience_uncounted (entity_type)"] if own is not None else []
    assert degradations.current() == noted


async def _replied(
    monkeypatch: pytest.MonkeyPatch, cut: coverage_tally.AnswerCut | None
) -> tuple[Any, ...]:
    """memory.search's reply to the answer's token for the group, which reads `k`, sent
    `include_per_item: true`, with `cut` held around it as the answer's tool call holds it:
    the op and the search it runs (`handle_memory_search`), over the store, embedder and
    model fakes of `install_search_fakes`, each vector read loading its namespace's label
    scope as `retrieval.label` does. The reply whole but for its timings, coverage block
    included, the per-item entry the transport adds to it, and what the request noted
    beside: whether its answer is verified, the label sets its reads let in, the namespaces
    its audience cut, the item rows its memo loaded, and whether it read a mirror."""
    asked = MemorySearchInput(
        org="acme",
        namespace="k",
        agent="a",
        query="renewal",
        top_k=2,
        coverage="full",
        namespace_scope="this",
        auto_touch=False,
    )

    async def vector_search(q: SearchQuery, *, ch: Any = None) -> list[SearchHit]:
        await label_scope.scope(q.org, [q.namespace])
        return list(HITS[q.namespace])

    async def no_visibility(org: str, namespaces: list[str]) -> dict[str, str]:
        return {}

    async def not_ended(*args: Any, **kwargs: Any) -> bool:
        return False

    async def group_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({"k"})

    install_search_fakes(monkeypatch)
    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    monkeypatch.setattr(vector_legs.namespace_visibility, "visibility_map", no_visibility)
    monkeypatch.setattr(handler.scan_ceiling, "refuse_search", _no_ceiling)
    monkeypatch.setattr(handler.serve_line, "mark_ended", not_ended)
    monkeypatch.setattr(reach, "_namespaces", group_reads)
    context.set_current_auth(ANSWER_TOKEN)
    request_work.begin()
    degradations.begin()
    per_item_scope.bind(PerItemScope(Items.ADMITTED, Rows.ADMITTED, counts=True))
    with (
        reach.bound(GROUP),
        request_work.collect_served() as served,
        coverage_tally.carrying(cut),
    ):
        out = await handler.handle_memory_search_op(asked)
        noted = (reach.withheld_namespaces(), served.admitted)
    reply = out.model_dump(mode="json")
    # Its timings, which differ from run to run.
    reply.pop("fallback_elapsed_ms")
    for timing in ("stage_ms", "loop_lag_ms"):
        reply["retrieval_work"].pop(timing)
    return (
        reply,
        per_item_scope.applied_entry(),
        fail_closed.answered_unverified(),
        noted,
        namespace_labels._memo().loaded,
        request_work.mirror_marked(),
    )


async def test_a_count_of_the_answers_cut_leaves_the_memory_search_reply_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer's cut holds a label set that carries items (`ItemSets`): its count loads
    the set's scope, spends every item row a memo may load, checks the set's items, checks
    a label namespace the group does not read and leaves the set's document out. None of
    it reaches the reply, its coverage block or per-item entry, the request's record of
    what it let in, cut or read through a mirror, or the item rows the request's own reads
    may load; the memories ranked at or above the pool's `top_k`-th hit are counted into
    the answer's cut alone. Fails when the count shares the request's label scopes, item
    memo, reach or per-item scope."""
    item_sets = ItemSets(monkeypatch)
    plain = await _replied(monkeypatch, None)
    cut = coverage_tally.AnswerCut("acme", "ans-1", ("s",))
    held = await _replied(monkeypatch, cut)
    # The pool's second hit scores 0.7: s1 and s2 rank at or above it, s3 below.
    assert cut.found == {("s", "s1"), ("s", "s2")}, "the count ran"
    assert held == plain
    reply, entry, unverified, (withheld, admitted), loaded, mirrored = held
    assert [hit["memory_key"] for hit in reply["results"]] == ["k1", "k2"]
    [leg] = reply["coverage"]["legs"]
    assert leg["state"] == "searched" and reply["coverage"].get("withheld", {}) == {}
    assert entry is not None and entry.left_out == 0 and not unverified
    assert withheld == frozenset() and CUT_SHADOW not in admitted and loaded == 0
    assert not mirrored
    assert item_sets.loaded_before and set(item_sets.loaded_before) == {0}


async def test_a_count_of_the_answers_cut_that_could_not_verify_counts_no_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gate check of the count that could not verify leaves the request's answer
    verified, and the count, which may have missed rows, counts nothing."""
    ItemSets(monkeypatch, unverified=True)
    plain = await _replied(monkeypatch, None)
    cut = coverage_tally.AnswerCut("acme", "ans-1", ("s",))
    assert await _replied(monkeypatch, cut) == plain
    assert cut.found == set() and plain[2] is False


@pytest.mark.parametrize("cut", [("s", "j"), ("j",)], ids=["the asker reads it", "not"])
async def test_a_memory_labelled_with_the_answers_cut_is_counted_into_the_answer(
    monkeypatch: pytest.MonkeyPatch,
    answer_cut: coverage_tally.AnswerCut,
    cut: tuple[str, ...],
) -> None:
    """A memory of `k`'s shadow whose label set names `s`, a namespace of the answer's cut,
    is left out by the token's label check: the count judges `k`'s label sets for the
    asker (`namespace_labels.judged_for_asker`), reads that set's rows alone beside the
    home legs, and counts the one ranked at or above the pool's `top_k`-th hit into the
    answer alone under `label`, never into the search's tally or pool. A cut that does not
    hold `s` counts none of it. Fails when such a memory is pooled, counted where the
    search's reply would show it, counted below the page, or counted for an asker whose
    cut does not name its label."""
    judged: list[frozenset[str] | None] = []

    async def scope(org: str, targets: Any) -> LabelScope:
        names = tuple(targets)
        asker = namespace_labels._asker_cut.get()
        judged.append(asker)
        withhold = {"k~derived": (7,)} if names == ("k",) and "s" in (asker or ()) else {}
        return LabelScope(targets=names, shadows={"k~derived": (5,)}, withhold=withhold)

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        if q.label is not None and q.label.shadows_only:
            return [_hit("w1", 0.8), _hit("w2", 0.1)]
        return list(HITS[q.namespace])

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    degradations.begin()
    held = replace(answer_cut, names=cut)
    ctx = _ctx(top_k=2)
    tally = await _carried(ctx, held)
    assert [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"]
    assert frozenset(cut) in judged, "the sets judged for the asker"
    # The pool's second hit scores 0.7: w1 ranks above it, w2 below.
    assert held.labelled == ({("k~derived", "w1")} if "s" in cut else set())
    assert tally.withheld == {} and not tally.audience_uncounted
    assert degradations.current() == []


async def test_the_asker_label_scopes_load_under_the_counts_step(
    monkeypatch: pytest.MonkeyPatch, answer_cut: coverage_tally.AnswerCut
) -> None:
    """The label scopes judged for the asker load in the count's step, named once. Fails
    when the load opens the step again inside it, or runs outside it."""
    tags: list[str] = []

    async def scope(org: str, targets: Any) -> LabelScope:
        if namespace_labels._asker_cut.get() is not None:
            tags.append(current_query_tag())
        return LabelScope(targets=tuple(targets))

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(retrieval, "vector_search", lambda q: _found(HITS[q.namespace]))
    with query_tag("memory.search req-1"):
        await _carried(_ctx(), answer_cut)
    assert tags == ["memory.search req-1 audience_count"]


async def _found(hits: list[SearchHit]) -> list[SearchHit]:
    return list(hits)


@pytest.mark.parametrize(
    "broken",
    [None, "unverified", "unreadable"],
    ids=["verified", "a gate check unverified", "label state unreadable"],
)
async def test_a_memory_label_count_that_cannot_judge_its_sets_counts_nothing(
    monkeypatch: pytest.MonkeyPatch,
    answer_cut: coverage_tally.AnswerCut,
    broken: str | None,
) -> None:
    """Through the request's label scope loader (`namespace_labels.request_scope`) over
    stores faked here: `k`'s shadow holds set 7, labelled with `k` and `s`, and the
    answer's token reads `k` alone, so the set is judged for the asker, whose cut holds
    `s`, and its memory ranked above the pool's `top_k`-th hit is counted. Where the
    count's gate check of `s` cannot be verified, or the label state cannot be read, while
    judging for the asker, the count leaves nothing withheld: no labelled memory is
    counted, and neither the tally, the request's notes nor its verified answer say
    anything of it, while the cut's own count stands. Fails when a memory is counted on a
    set no verified read judged, or when the failure reaches the search's reply."""
    from server.auth import authz
    from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets

    def judging() -> bool:
        return namespace_labels._asker_cut.get() is not None

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        if broken == "unreadable" and judging():
            raise namespace_labels.LabelStateUnavailable()
        held = {"k~derived": ShadowSets((ShadowSet(7, ("k#0", "s#0")),))}
        return {s: held.get(s, ShadowSets()) for s in shadows}

    async def row_reach(org: str, name: str, role: Any = None) -> bool | None:
        if name == "s" and broken == "unverified" and judging():
            return None
        return name == "k"

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def plain(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        return LabelScope(targets=targets, org=org)

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        if q.label is not None and q.label.shadows_only:
            assert q.label.shadows == {"k~derived": (7,)}
            return [_hit("w1", 0.8), _hit("w2", 0.1)]
        return list(HITS[q.namespace])

    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "_scope", plain)
    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: ANSWER_TOKEN)
    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    request_work.begin()
    degradations.begin()
    held = replace(answer_cut, names=("s",))
    ctx = _ctx(top_k=2)
    tally = await _carried(ctx, held)
    assert [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"]
    # The pool's second hit scores 0.7: w1 ranks above it, w2 below.
    assert held.labelled == ({("k~derived", "w1")} if broken is None else set())
    assert held.found == {("s", "s1"), ("s", "s2")}, "the cut's own count stands"
    assert tally.withheld == {} and not tally.audience_uncounted
    assert degradations.current() == [] and not fail_closed.answered_unverified()


@pytest.mark.parametrize("broken", ["no_room", "fails", "slow"])
async def test_a_count_of_the_memories_labelled_with_the_answers_cut_not_finished_marks_nothing(
    monkeypatch: pytest.MonkeyPatch, answer_cut: coverage_tally.AnswerCut, broken: str
) -> None:
    """The read of the memories labelled with the answer's cut is not sent when the pool
    has no free slot for it once their scope is judged, and one that fails or is still
    running after the wait is stopped: the page is served, no labelled memory is counted,
    and neither the tally nor the request's notes say anything of it. Fails when that
    count fails the page, counts, or marks the search's own reply."""
    stopped = asyncio.Event()
    labelled_reads: list[str] = []

    async def scope(org: str, targets: Any) -> LabelScope:
        names = tuple(targets)
        asker = namespace_labels._asker_cut.get() or ()
        withhold = {"k~derived": (7,)} if names == ("k",) and "s" in asker else {}
        return LabelScope(targets=names, shadows={"k~derived": (5,)}, withhold=withhold)

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        if q.label is not None and q.label.shadows_only:
            labelled_reads.append(q.namespace)
            if broken == "fails":
                raise ConnectionError("store down")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.set()
                raise
        return list(HITS[q.namespace])

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(retrieval, "vector_search", vector_search)
    monkeypatch.setattr(audience_count, "pool_has_room", lambda slots: broken != "no_room")
    monkeypatch.setattr(coverage_tally, "COUNT_WAIT_S", 0.01)
    degradations.begin()
    ctx = _ctx(top_k=2)
    tally = await _carried(ctx, answer_cut)
    assert [h.memory_key for h in ctx.all_hits] == ["k1", "k2", "k3"]
    assert answer_cut.labelled == set() and tally.withheld == {}
    assert not tally.audience_uncounted and degradations.current() == []
    assert bool(labelled_reads) is (broken != "no_room")
    assert stopped.is_set() is (broken == "slow")
