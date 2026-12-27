"""A search's facet counts beside its ranked legs (`knowledge_search._run_search`,
`facet_reads.joined`, `stop_counts`, `CheckedSearch`) and in its coverage (`_covered`). A
defect these fail on: counts that wait for the query's embedding and ranking rather than
run beside them, a count query built for a search that counts nothing, a failed or
cancelled search that leaves its count running or its failure unretrieved, counts that
hold the hits past the caller's cut, a search with no cut that answers before its counts
arrive, a refusal of the request swallowed as a failed count, a failed count that fails
the hits, a count that left items out or could not be read without a coverage leg saying
so, a mirror check the counts lost that leaves the documents leg searched whole, and an
answer that falls back to its ordinary hits while still counting the mirrored copies it
judged unservable."""

from __future__ import annotations

import asyncio
import gc
import math
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import cut_deadline
from server.core.errors import BackendUnavailableError, OverloadedError, ValidationError
from server.core.read_envelope import LegCoverage
from server.knowledge.api.models_facets import FacetFieldCounts
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeSearchOutput
from server.knowledge.app import facet_reads, knowledge_search, source_publication
from server.knowledge.app.knowledge_search import SearchRequest, _covered, _sourced
from server.knowledge.app.source_access import ReadPlan

COUNTS = {"component": FacetFieldCounts(values=[], other_count=0, distinct_values=0, missing=3)}
ASK = facet_reads.FacetAsk(count_fields=("component",), count_values=10)
REQUEST = SearchRequest(
    KnowledgeSearchInput(org="acme", namespace="eng", query="q", facet_counts=["component"]),
    ("eng",),
    (),
    facets=ASK,
)


def _task(result: Any) -> asyncio.Task[Any]:
    async def run() -> Any:
        if isinstance(result, BaseException):
            raise result
        return result

    return asyncio.create_task(run())


async def test_nothing_counted_answers_nothing() -> None:
    assert await facet_reads.joined(None, None) == facet_reads.Counted()


async def test_a_refusal_of_the_request_is_raised() -> None:
    refused = ValidationError("no", reason="person_grouping_denied")
    with pytest.raises(ValidationError):
        await facet_reads.joined(_task(refused), None)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (BackendUnavailableError("down"), "BACKEND_UNAVAILABLE"),
        # what a read that finds no free stream slot raises
        (OverloadedError("busy"), "OVERLOADED"),
        (RuntimeError("x"), "INTERNAL_ERROR"),
    ],
)
async def test_a_failed_count_is_an_unavailable_leg(error: Exception, reason: str) -> None:
    got = await facet_reads.joined(_task(error), None)
    assert got.counts is None and got.leg is not None
    assert (got.leg.leg, got.leg.state, got.leg.reason) == ("facet_counts", "unavailable", reason)


async def test_counts_that_left_items_out_are_a_partial_leg() -> None:
    plan = ReadPlan("acme", marked=True, failed=True)
    got = await facet_reads.joined(_task(facet_reads.CountsRead(COUNTS, "access_lists")), plan)
    assert got.counts == COUNTS and got.leg is not None
    assert (got.leg.state, got.leg.reason) == ("partial", "access_lists")
    assert got.mirrors_unread and not got.mirrored


async def _held(began: asyncio.Event, stopped: asyncio.Event) -> facet_reads.CountsRead:
    """Counts that say they began in `began`, end only when cancelled, and say so in
    `stopped`."""
    began.set()
    try:
        await asyncio.sleep(60)
    finally:
        stopped.set()
    return facet_reads.CountsRead(COUNTS)


async def test_counts_still_running_near_the_cut_are_stopped_and_the_hits_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    began, stopped = asyncio.Event(), asyncio.Event()

    async def counts(*_: Any) -> facet_reads.CountsRead:
        return await _held(began, stopped)

    async def ranked(*_: Any) -> Any:
        await asyncio.wait_for(began.wait(), 5)
        return SimpleNamespace(
            output=KnowledgeSearchOutput(results=[], embedding_model="m"), lost=False
        )

    monkeypatch.setattr(facet_reads, "counts", counts)
    monkeypatch.setattr(knowledge_search, "_ranked_search", ranked)
    _fake_embedder(monkeypatch)
    # The hits are rendered with only the reserve they need left before the caller's cut.
    with cut_deadline.cut_by(lambda: facet_reads.CUT_RESERVE_S):
        got = await asyncio.wait_for(knowledge_search._run_search(REQUEST, ReadPlan("acme")), 5)
    assert stopped.is_set()
    assert got.output.facet_counts is None and got.output._facet_leg is not None
    assert (got.output._facet_leg.state, got.output._facet_leg.reason) == ("cut_off", "deadline")
    # Counts that end in time under a cut are served.
    with cut_deadline.cut_by(lambda: 5.0):
        done = await facet_reads.joined(_task(facet_reads.CountsRead(COUNTS)), None)
    assert done.counts == COUNTS and done.leg is None


async def test_a_search_with_no_cut_waits_until_its_counts_arrive() -> None:
    arrive = asyncio.Event()

    async def counts() -> facet_reads.CountsRead:
        await arrive.wait()
        return facet_reads.CountsRead(COUNTS)

    with cut_deadline.cut_by(lambda: math.inf):
        waiting = asyncio.create_task(facet_reads.joined(asyncio.create_task(counts()), None))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not waiting.done()
        arrive.set()
        got = await asyncio.wait_for(waiting, 5)
    assert got.counts == COUNTS and got.leg is None


async def test_a_search_cancelled_while_it_waits_for_its_counts_stops_them() -> None:
    began, stopped = asyncio.Event(), asyncio.Event()
    counting = asyncio.create_task(_held(began, stopped))
    waiting = asyncio.create_task(facet_reads.joined(counting, None))
    await asyncio.wait_for(began.wait(), 5)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert stopped.is_set() and counting.cancelled()


def _fake_embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        knowledge_search, "get_embedder", lambda: type("E", (), {"model_name": "fake"})()
    )


async def test_counts_and_ranking_run_side_by_side(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each ends only once the other has started: run one after the other, they time out.
    counting, ranking = asyncio.Event(), asyncio.Event()

    async def counts(*_: Any) -> facet_reads.CountsRead:
        counting.set()
        await asyncio.wait_for(ranking.wait(), 5)
        return facet_reads.CountsRead(COUNTS)

    async def ranked(*_: Any) -> Any:
        ranking.set()
        await asyncio.wait_for(counting.wait(), 5)
        return SimpleNamespace(
            output=KnowledgeSearchOutput(results=[], embedding_model="m"), lost=False
        )

    monkeypatch.setattr(facet_reads, "counts", counts)
    monkeypatch.setattr(knowledge_search, "_ranked_search", ranked)
    _fake_embedder(monkeypatch)
    got = await knowledge_search._run_search(REQUEST, ReadPlan("acme"))
    assert got.output.facet_counts == COUNTS and got.output._facet_leg is None


async def test_a_search_that_counts_nothing_builds_no_count_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[tuple[Any, ...]] = []

    async def ranked(*_: Any) -> Any:
        return SimpleNamespace(
            output=KnowledgeSearchOutput(results=[], embedding_model="m"), lost=False
        )

    monkeypatch.setattr(knowledge_search, "count_query", lambda *args: built.append(args))
    monkeypatch.setattr(knowledge_search, "_ranked_search", ranked)
    _fake_embedder(monkeypatch)
    plain = SearchRequest(
        KnowledgeSearchInput(org="acme", namespace="eng", query="q"), ("eng",), ()
    )
    got = await knowledge_search._run_search(plain, ReadPlan("acme"))
    assert built == [] and got.output.facet_counts is None


async def test_a_render_that_lost_its_mirrored_hits_withdraws_mirrored_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held: list[facet_reads.CountsRead] = []

    async def counts(*_: Any) -> facet_reads.CountsRead:
        return held[0]

    async def ranked(*_: Any) -> Any:
        return SimpleNamespace(
            output=KnowledgeSearchOutput(results=[], embedding_model="m"), lost=True
        )

    monkeypatch.setattr(facet_reads, "counts", counts)
    monkeypatch.setattr(knowledge_search, "_ranked_search", ranked)
    _fake_embedder(monkeypatch)
    held.append(facet_reads.CountsRead(COUNTS, None, mirrored=True))
    lost = (await knowledge_search._run_search(REQUEST, ReadPlan("acme"))).output
    assert lost.facet_counts is None and lost._facet_leg is not None
    assert (lost._facet_leg.state, lost._facet_leg.reason) == ("unavailable", "sources_unread")
    # Counts of the ordinary items alone stand beside the ordinary hits.
    held[0] = facet_reads.CountsRead(COUNTS, None, mirrored=False)
    kept = (await knowledge_search._run_search(REQUEST, ReadPlan("acme"))).output
    assert kept.facet_counts == COUNTS and kept._facet_leg is None


async def test_an_ordinary_fallback_withdraws_counts_that_held_mirrored_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Renderer:
        marked = True

        async def render(self, *_: Any) -> KnowledgeSearchOutput:
            return KnowledgeSearchOutput(results=[], embedding_model="m")

    discarded: list[object] = []
    monkeypatch.setattr(source_publication, "discard", discarded.append)
    proofs = object()  # the proofs of the mirrored hits, which fail
    checked = knowledge_search.CheckedSearch(
        KnowledgeSearchOutput(results=[], embedding_model="m", facet_counts=COUNTS),
        proofs,  # type: ignore[arg-type]
        _Renderer(),  # type: ignore[arg-type]
        [],
        0,
        counted=facet_reads.Counted(COUNTS, mirrored=True),
        facets=ASK,
    )
    out = await checked.ordinary()
    assert discarded == [proofs] and checked.lost
    assert out.facet_counts is None and out._facet_leg is not None
    assert (out._facet_leg.state, out._facet_leg.reason) == ("unavailable", "sources_unread")


async def test_a_search_that_fails_cancels_its_count(monkeypatch: pytest.MonkeyPatch) -> None:
    began, stopped = asyncio.Event(), asyncio.Event()

    async def counts(*_: Any) -> Any:
        began.set()
        try:
            await asyncio.sleep(60)
        finally:
            stopped.set()

    async def ranked(*_: Any) -> Any:
        # The count runs while the query is embedded and ranked.
        await asyncio.wait_for(began.wait(), 5)
        raise RuntimeError("the ranking failed")

    monkeypatch.setattr(facet_reads, "counts", counts)
    monkeypatch.setattr(knowledge_search, "_ranked_search", ranked)
    _fake_embedder(monkeypatch)
    with pytest.raises(RuntimeError, match="the ranking failed"):
        await knowledge_search._run_search(REQUEST, ReadPlan("acme"))
    assert stopped.is_set()


async def test_cancelling_a_count_retrieves_the_failure_it_ends_with() -> None:
    """A count that failed before the search did, or that fails as it is cancelled, is
    not reported as a task exception never retrieved once it is gone: fails when
    `stop_counts` leaves that failure unread."""

    async def failing_on_cancel() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise RuntimeError("late") from None

    loop = asyncio.get_running_loop()
    reported: list[dict[str, Any]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: reported.append(context))
    try:
        for task in (_task(RuntimeError("early")), asyncio.create_task(failing_on_cancel())):
            await asyncio.sleep(0)
            await facet_reads.stop_counts(task)
            assert task.done() and not task.cancelled()
        del task
        gc.collect()
    finally:
        loop.set_exception_handler(previous)
    assert reported == []


def test_the_coverage_names_the_counts_leg_and_scope() -> None:
    asked = KnowledgeSearchInput(org="acme", namespace="eng", query="q")
    served = KnowledgeSearchOutput(results=[], embedding_model="m", facet_counts=COUNTS)
    served._facet_leg = LegCoverage(leg="facet_counts", state="partial", reason="access_lists")
    served._facet_mirrors_unread = True
    cov = _covered(asked, _sourced(served, []), None)
    legs = {leg.leg: leg for leg in cov.legs}
    assert (legs["knowledge"].state, legs["knowledge"].reason) == ("partial", "sources_unread")
    assert (legs["facet_counts"].state, legs["facet_counts"].reason) == ("partial", "access_lists")
    assert cov.facet_counts_scope == "filters" and not cov.complete
    assert "facet counts (too many access lists to check)" in cov.summary
    plain = _covered(
        asked, _sourced(KnowledgeSearchOutput(results=[], embedding_model="m"), []), None
    )
    assert plain.facet_counts_scope is None
    assert [leg.leg for leg in plain.legs] == ["knowledge"]
