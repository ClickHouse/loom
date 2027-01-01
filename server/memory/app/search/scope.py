"""The request's scope: the config-plane reads launched ahead of first use, and
the namespaces and canonical entity filter the legs search.

`_SearchRun` carries that state between the orchestrator's phases."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from contextlib import ExitStack
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any

from server.auth.fanout import AudienceCut, Fanout, resolve_fanout
from server.core.background import create_deferred_task
from server.core.errors import VectorInputTooLargeError
from server.core.llm_free import reads_llm_free
from server.core.shielded import to_its_end
from server.llm.embedding_route import Reads
from server.memory.api.models_search import SEARCH_ENTITY_FILTER_MAX, MemorySearchInput
from server.memory.app import identity as identity_app
from server.memory.app import private_notes, type_filter
from server.memory.app.identity import EntityIdentity
from server.memory.app.private_notes import PrivateReach
from server.memory.app.recall_credit import CreditDecision
from server.memory.app.search import type_check
from server.memory.app.search.context import NamespaceOrder
from server.memory.app.search.query_plan import _enrichment_parser_gate_active
from server.memory.domain.graph_quality import names_only
from server.memory.domain.search_types import Overlay

log = logging.getLogger(__package__)

# Each namespace's identity and the names its legs bind (`identity.search_names`).
_Names = tuple[dict[str, EntityIdentity], dict[str, list[str]]]


def _retain_task_result(task: asyncio.Task[Any]) -> None:
    """Done-callback that marks an abandoned task's outcome as observed.

    Pre-launched config reads are normally awaited on the main path; if
    an exception unwinds the handler first, the orphaned task must not
    log "exception was never retrieved" at GC time.
    """
    if not task.cancelled():
        task.exception()


@dataclass(slots=True)
class _SearchRun:
    """Request-scoped state handle_memory_search's phases hand each other
    that SearchContext does not carry: the config-plane reads launched ahead
    of first use and the namespace / entity scope they resolve. Built once
    per call by `_launch_scope_reads`; recursive calls build their own."""

    rerank_override: str
    rerank_cfg_task: asyncio.Task[Any] | None
    calibration_task: asyncio.Task[Any]
    fanout_task: asyncio.Task[Fanout] | None
    # Which namespaces the caller took up (`taken_up.launch_take_up_read`); None when the
    # request gets no taken-up hit.
    taken_up_namespaces_task: asyncio.Task[list[str]] | None = None
    # Where the caller's private notes are (`private.launch_reach`); None when the request
    # gets none.
    private_reach_task: asyncio.Task[PrivateReach | None] | None = None
    # The recall-credit decision (`launch_recall_decision`); None when the pass cannot
    # credit (auto-touch off, or merged into its parent).
    recall_decision_task: asyncio.Task[CreditDecision] | None = None
    # Scope, filled before the embed (parser-gate prelaunch) or after it.
    namespaces: list[str] = field(default_factory=list)
    namespace_order: NamespaceOrder = "directory"
    namespaces_skipped: list[str] = field(default_factory=list)
    # The caller's namespaces of the fan-out that the request's audience cut, which the
    # search counts candidates of and serves none of (`audience_count`); None for a search
    # that reads no fan-out, which counts nothing.
    audience_cut: AudienceCut | None = None
    # The searched names' canonical forms some namespace does not hide; per namespace,
    # the names its legs bind and the identity that widened them (`identity.search_names`).
    effective_entity_filter: list[str] = field(default_factory=list)
    entity_filter_by_ns: dict[str, list[str]] = field(default_factory=dict)
    identity_by_ns: dict[str, EntityIdentity] = field(default_factory=dict)
    identity_task: asyncio.Task[_Names] | None = None
    identity_prelaunched: bool = False
    # Under `entity_type`, the read of the type's entity names in each namespace it resolved
    # in (`type_check.settle`): phase 9 resolves the type and narrows `namespaces` before
    # the embed, the read overlaps the embed, and phase 11 awaits it into `type_scope`.
    type_task: asyncio.Task[type_check.TypeScope] | None = None
    type_scope: type_check.TypeScope | None = None
    # Set once the retrieval stages ran; read by the fallback, verdict and
    # output phases (every return path reports the same values).
    ns_calibration: Any = None
    top_k_ceiling: int = 0
    retrieval_cost_estimate: dict[str, Any] = field(default_factory=dict)
    graph_seeds: int = 0
    graph_neighbors: int = 0
    triples_matched: int = 0
    # The side legs the orchestrator launched after the scope reads.
    side_tasks: list[asyncio.Task[Any] | None] = field(default_factory=list)
    # The term leg (`term_leg.launch`), launched once the search is admitted and joined
    # after the verdict.
    term_task: asyncio.Task[Any] | None = None
    # Each namespace's search overlay under the Postgres authority (`overlay.admit`).
    overlays: dict[str, Overlay] = field(default_factory=dict)
    # Sequential reads, entered when the gap read found an unconfirmed marker or waited
    # (`overlay.admit`), and left by `close`.
    sequential_scope: ExitStack = field(default_factory=ExitStack)

    async def __aenter__(self) -> _SearchRun:
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        failure: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        await self.close(failure=failure)

    def cancel_pending(self) -> list[asyncio.Task[Any]]:
        """Cancel every task this pass launched that is still running: what an early return,
        an exception or a `wait_for` timeout cancelling a re-entrant pass left unawaited,
        and a recall-credit decision that no served hit needed. The closer read a cancelled
        decision joined is shared and runs on (`recall_credit._CLOSER_READS`)."""
        tasks = [
            task
            for task in (
                self.rerank_cfg_task,
                self.calibration_task,
                self.fanout_task,
                self.taken_up_namespaces_task,
                self.private_reach_task,
                self.identity_task,
                self.type_task,
                self.term_task,
                self.recall_decision_task,
                *self.side_tasks,
            )
            if task is not None
        ]
        for task in tasks:
            if not task.done():
                task.cancel()
        return tasks

    async def close(self, *, failure: BaseException | None = None) -> None:
        """Join the pass's cancelled children before leaving its read scope."""
        tasks = self.cancel_pending()

        async def stopped() -> None:
            await asyncio.gather(*tasks, return_exceptions=True)

        try:
            if any(not task.done() for task in tasks):
                await to_its_end(stopped(), name="memory.search.cleanup")
        except asyncio.CancelledError:
            # Keep the first failed read after repeated cancellation during its cleanup.
            if failure is None:
                raise
        finally:
            self.sequential_scope.close()


def _launch_scope_reads(input: MemorySearchInput) -> _SearchRun:
    """Phase 4: launch the config-plane reads (rerank config, calibration, fan-out
    namespaces, taken-up namespaces, private notes) as tasks so they overlap the
    plan/LLM/embed phases, and start the recall-credit decision (`launch_recall_decision`),
    which runs on the pass's scan slots beside retrieval."""
    from server.memory.app.embedder_calibration import resolve_calibration
    from server.memory.app.rerank import get_namespace_rerank_config
    from server.memory.app.search import private, taken_up
    from server.memory.app.search.telemetry import launch_recall_decision

    # Config-plane reads depend only on request identity, so they run
    # concurrently with the plan/LLM/embed stages and are awaited at first use.
    request_rerank_override = (input.rerank or "").strip()
    _rerank_cfg_task: asyncio.Task[Any] | None = None
    # A reranker is a model call: an LLM-free read runs only the one its request names.
    if not request_rerank_override and not reads_llm_free():
        _rerank_cfg_task = create_deferred_task(
            get_namespace_rerank_config(input.org, input.namespace)
        )
        _rerank_cfg_task.add_done_callback(_retain_task_result)
    _calibration_task = create_deferred_task(resolve_calibration(input.org, input.namespace))
    _calibration_task.add_done_callback(_retain_task_result)
    _fanout_task: asyncio.Task[Fanout] | None = None
    if input.namespace_scope == "all_mine":
        _fanout_task = create_deferred_task(resolve_fanout(input.org))
        _fanout_task.add_done_callback(_retain_task_result)
    return _SearchRun(
        rerank_override=request_rerank_override,
        rerank_cfg_task=_rerank_cfg_task,
        calibration_task=_calibration_task,
        fanout_task=_fanout_task,
        taken_up_namespaces_task=taken_up.launch_take_up_read(input),
        private_reach_task=private.launch_reach(input),
        recall_decision_task=launch_recall_decision(input),
    )


def query_reads(input: MemorySearchInput, run: _SearchRun) -> Reads:
    """The namespaces the search reads with its query's vectors, which decide whether an
    org's embedding route carries the query (`embedding_route.reading`): the addressed
    namespace of a search of it alone. A search that also reads the caller's other
    namespaces, those it took up or a person's private notes names no single one: they are
    settled beside the embed, and the caller's personal collection, which they hold, is
    outside every route anyway. A caller who is no person has no private notes to read."""
    if run.fanout_task or run.taken_up_namespaces_task:
        return Reads.unnamed(input.org)
    if run.private_reach_task and private_notes.asking_person(input.org):
        return Reads.unnamed(input.org)
    return Reads.of(input.org, (input.namespace,))


async def _settle_namespaces(
    input: MemorySearchInput, run: _SearchRun, actual_work: dict[str, Any]
) -> None:
    """The namespaces this search reads, onto `run`. "all_mine" reads the caller's fan-out
    (`server.auth.fanout`: its kinds, its cap) led by the addressed `input.namespace`:
    membership may only widen the search, never redirect it. Under an audience it also
    notes the fan-out's namespaces the audience cut."""
    run.namespaces = [input.namespace]
    if run.fanout_task is not None:
        fanout = await run.fanout_task
        run.namespaces, run.namespaces_skipped = fanout.split(input.namespace)
        run.namespace_order = (
            "named" if fanout.named else "token" if fanout.ordered else "directory"
        )
        run.audience_cut = fanout.audience_cut
    actual_work["namespace_count"] = len(run.namespaces)


def _entity_filter(input: MemorySearchInput, llm_query_entities: list[str]) -> list[str]:
    """The entity filter before canonicalisation: the caller's own wins over the
    entities the intent parser found. A name too long to be one is left out, so a failed
    canonical lookup never binds it."""
    if len(input.entity_filter) > SEARCH_ENTITY_FILTER_MAX:
        raise VectorInputTooLargeError("entity_filter accepts at most 64 raw names")
    entities = names_only(input.entity_filter or [])
    if entities:
        return entities
    if len(llm_query_entities) > SEARCH_ENTITY_FILTER_MAX:
        raise VectorInputTooLargeError("entity_filter accepts at most 64 raw names")
    return names_only(llm_query_entities)


def _search_names(
    input: MemorySearchInput, run: _SearchRun, names: list[str]
) -> Coroutine[Any, Any, _Names]:
    """The identity read of a search's names (`identity.search_names`), over the
    namespaces settled when it is made: the caller's `entity_filter` names are asked;
    the intent parser's are extracted, and an identity entry lists them only when a
    person hides them."""
    own = bool(names_only(input.entity_filter or []))
    return identity_app.search_names(
        input.org,
        list(run.namespaces),
        names if own else [],
        extracted=[] if own else names,
        op="memory.search",
    )


async def _prelaunch_canonical_lookup(
    input: MemorySearchInput,
    run: _SearchRun,
    llm_query_entities: list[str],
    actual_work: dict[str, Any],
) -> None:
    """Phase 9 (parser gate or `entity_type`): resolve the namespace + entity scope before
    the embed and launch the identity read of the asked names, and the read of the type's
    entity names (`type_check.settle`), so they overlap the embed RTT. The type resolves
    first (`resolve_each`, its snapshots mostly cached), so a type that names an accepted
    one nowhere is refused before any provider call, and a namespace it names none in is
    neither searched, counted nor read for names. Writes the scope and the tasks into
    `run`; otherwise `run` is left untouched and the scope is resolved serially after the
    embed."""
    typed = type_check.asked(input)
    if not typed and not _enrichment_parser_gate_active(input):
        return
    await _settle_namespaces(input, run, actual_work)
    asked = _entity_filter(input, llm_query_entities)
    if typed:
        resolved = await type_filter.resolve_each(input.org, run.namespaces, str(input.entity_type))
        run.namespaces = [ns for ns in run.namespaces if ns in resolved.filters]
        actual_work["namespace_count"] = len(run.namespaces)
        run.type_task = create_deferred_task(type_check.settle(input, resolved))
        run.type_task.add_done_callback(_retain_task_result)
    if asked:
        run.identity_task = create_deferred_task(_search_names(input, run, asked))
        run.identity_task.add_done_callback(_retain_task_result)
    run.identity_prelaunched = True


async def _resolve_entity_scope(
    input: MemorySearchInput,
    run: _SearchRun,
    llm_query_entities: list[str],
    actual_work: dict[str, Any],
) -> None:
    """Phase 11: settle the namespaces searched and the names each namespace's legs bind
    — serially here, or by awaiting the read phase 9 prelaunched. A cluster above 256
    names is cut with `identity_capped`; a failed read answers names as written. Under
    `entity_type`, each namespace's names of the type, which phase 9 started reading
    (`type_check.settle`) over the namespaces the type resolved in. Writes the result into
    `run`."""
    names: _Names | None = None
    if not run.identity_prelaunched:
        # Default (serial) path: entity-filter build, namespace resolution and the
        # identity read all run here, after the embed.
        await _settle_namespaces(input, run, actual_work)
        asked = _entity_filter(input, llm_query_entities)
        if asked:
            names = await _search_names(input, run, asked)
    elif run.identity_task is not None:
        # Parallel path: the read was launched before the embed and overlapped its RTT.
        names = await run.identity_task
    if run.type_task is not None:
        run.type_scope = await run.type_task
    if names is None:
        return
    run.identity_by_ns, run.entity_filter_by_ns = names
    run.effective_entity_filter = identity_app.visible_names(run.identity_by_ns)
