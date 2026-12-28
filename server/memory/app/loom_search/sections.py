"""The sections `search.query` runs: each corpus is a registered section, every
applicable section runs at once under one deadline, and each one's state becomes a
coverage leg.

A section never reads the clock. `run_sections` owns the one `Deadline`: what is left of
the op's latency budget less a fixed reserve for assembling and rendering the answer, and
never less than a short window after the request's preparation; a section that bounds a
wait of its own by it reads what is left (`cut_deadline.left_s`). A section still running
then is cancelled, its reads stop in ClickHouse (`ch.stops_when_cut`), and it is reported
`cut_off` with reason `deadline` while its finished peers are served; a wait in it that
can fail open, the local reranker's for its slot, ends first. A section
that raised is reported `unavailable` with its error code, and one that its own bound
stopped is `cut_off` with reason `timeout`. A section that cannot answer the request
reports a `skipped` leg from `applies` and is not started. A section's last step that
waits until every section answered runs under the same deadline (`finish_section`), and
the sections before it under one brought forward by the step's reserve (`Earlier`), so a
section that runs to the deadline leaves the step its time. The built-in sections are
registered by `fanout.py`.

A request that names its namespaces runs its sections inside `named_scope`, so each
reads the readable names alone, up to its own cap; with none readable, every section is
skipped. At another time a section that reads only what is held now is skipped
(`time_skip`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from server.auth.fanout import named_scope
from server.core import ch, cut_deadline
from server.core.background import retrieve_task
from server.core.errors import LoomServerError, caller_text, error_code
from server.core.read_envelope import (
    Applied,
    Coverage,
    CoverageNotes,
    CoverageView,
    LegCoverage,
    LegState,
    SourceCoverage,
    TrimmedReason,
    WithheldReason,
)
from server.memory.domain.search_types import Looked
from server.observability import degradations
from server.observability.budgets import request_time_left_s

if TYPE_CHECKING:
    from server.core.past_time import Instants
    from server.knowledge.api.models_docset import LiteralOutcome
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app.knowledge_search import SearchScope
    from server.knowledge.app.repo_docs import RepoSearchRequest
    from server.knowledge.app.source_access import ReadPlan
    from server.knowledge.app.source_filter import SourceSelection
    from server.knowledge.domain.search_order import Order
    from server.live.domain.model import LegResult
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search.tracker_leg import TrackerSearchPlan
    from server.memory.app.search_pages import ParkedPage

log = logging.getLogger(__name__)

# not a setting: the time after the sections that assembling and rendering the answer takes
SEARCH_RESERVE_S = 0.3
# The least time the sections get after the request's preparation, so a preparation that
# spent the budget still serves the sections that answer at once.
# not a setting: the op's latency budget is the knob; this only keeps the sections a window
SECTION_MIN_WINDOW_S = 0.5
# not a setting: how long a cancelled section gets to unwind before the answer leaves
_CANCEL_WAIT_S = 0.1


# A literal, document, facet or link filter of the request (`plan_filters`), which a section
# either honours or reports itself skipped for (`filter_skip`).
PlanFilter = Literal[
    "contains",
    "contains_whole",
    "match_all",
    "uri_prefix",
    "session_ids",
    "source_classes",
    "formats",
    "block_types",
    "facets",
    "linked_to",
    "not_linked",
]


def plan_filters(input: SearchInput) -> frozenset[PlanFilter]:
    """The literal, document, facet and link filters `input` sets. `contains_whole`
    without `contains` sets none, and neither does an empty `facets`."""
    on: dict[PlanFilter, bool] = {
        "contains": input.contains is not None,
        "contains_whole": input.contains is not None and input.contains_whole,
        "match_all": input.match == "all",
        "uri_prefix": bool(input.uri_prefix),
        "session_ids": bool(input.session_ids),
        "source_classes": bool(input.source_classes),
        "formats": bool(input.formats),
        "block_types": bool(input.block_types),
        # Only knowledge items carry facets.
        "facets": bool(input.facets),
        "linked_to": input.linked_to is not None,
        "not_linked": input.not_linked is not None,
    }
    return frozenset(name for name, set_ in on.items() if set_)


@dataclass(frozen=True)
class Seen:
    """The refs a request's `exclude` names, by the section that serves them: document
    hit refs, conversation turn refs, memory keys, and catalogue card addresses and hit
    refs."""

    documents: tuple[str, ...] = ()
    turns: frozenset[str] = frozenset()
    keys: tuple[str, ...] = ()
    # The `catalog://` addresses a catalogue hit's `next` reads and the refs of catalogue
    # hits (`card_ref`): a hit whose card the caller has read, or whose ref it names, is
    # left out.
    cards: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SearchPlan:
    """What one `search.query` request reads, settled by `build_plan` before any section
    starts."""

    input: SearchInput
    org: str
    namespace: str
    agent: str
    query: str
    top_k: int
    # The scope the fan-out was read under: the request's, else `all_mine`, or `this` at
    # another time; `all_mine` for a named set, and `this` when the namespace read failed.
    namespace_scope: Literal["this", "all_mine"]
    # The readable namespaces the fan-out reads.
    namespaces: tuple[str, ...]
    # The readable namespaces past `memory_search_fanout_max_namespaces`.
    namespaces_skipped: tuple[str, ...]
    # The code scope's repository namespace the caller may read; "" for none.
    repo_namespace: str
    # The prepared tracker search, the error its preparation raised, or None when it was
    # not prepared (`reviewed_only`, a narrowed read).
    tracker: TrackerSearchPlan | Exception | None
    # The sections selected and applicable; a corpus left out is not listed in coverage.
    sections: frozenset[str]
    # The token reads below the whole namespace.
    narrowed: bool
    view: CoverageView
    # The knowledge scope and its source access, or the error resolving the scope raised
    # with an empty access; None when the knowledge section does not run. A read of
    # mirrored items runs every section as private work.
    knowledge: tuple[RepoSearchRequest | Exception, ReadPlan] | None
    # The similarity under which the knowledge section leaves a hit out: `min_similarity`,
    # else `mcp_loom_search_knowledge_min_similarity`; 0 keeps every hit.
    min_similarity: float
    # The literal and document filters the request sets (`plan_filters`), which each
    # section honours or is skipped for (`filter_skip`).
    filters: frozenset[PlanFilter]
    # Seconds the live section may take: `live_deadline_ms`, else
    # `knowledge_live_search_timeout_s`, at most `knowledge_live_search_timeout_max_s`.
    live_deadline_s: float | None = None
    # `live_deadline_ms` as the clamp served it; None when it was served as sent.
    live_applied: Applied | None = None
    # The page `page` names, as the handler read it to check it before the plan; the
    # memory section serves it without reading it again. None on a first page.
    parked: ParkedPage | None = None
    # The order the request is served in (`search_order.order_for`): relevance, or newest
    # first, which a query with no word and a filter lists in (`listing`).
    order: Order = "relevance"
    # The query holds no word: the knowledge section lists what its filters keep.
    listing: bool = False
    # `order` as the rule served it otherwise than sent; None when served as sent.
    order_applied: Applied | None = None
    # `recheck_permissions` as the clamp served it (`permission_recheck.clamp`); None
    # when served as sent.
    recheck_applied: Applied | None = None
    # The knowledge scope under `sources` and `kinds` (`resolve_scope`): the namespaces
    # that hold the sources they select, and those sources. Resolved once for the
    # sections that honour them; None when the request sends neither.
    source_scope: SearchScope | None = None
    # The refs `exclude` names, which the knowledge, conversation, memory and catalogue
    # sections leave out.
    exclude: Seen = Seen()
    # The readable names of the request's `namespaces`, which every section reads instead
    # of its fan-out, each up to its own cap (`named_scope`); None when it names none.
    named: tuple[str, ...] | None = None
    # How many names of the request's `namespaces` the caller cannot read or that do not
    # exist, counted alike and never named; None when it names none.
    unread_count: int | None = None
    # The instants the request's time fields ask for; None for what is held now.
    instants: Instants | None = None
    # The `knowledge.search` input the knowledge section sends at the request's record
    # time, checked before any section starts; None when it does not read then.
    knowledge_at: KnowledgeSearchInput | None = None
    # The request's audience cut the code scope's repository namespace, which
    # `repo_namespace` then leaves out: no leg counts its documents or decisions.
    repo_cut: bool = False

    @property
    def selection(self) -> SourceSelection | None:
        """The sources `sources` and `kinds` select; None when the request sends neither."""
        return None if self.source_scope is None else self.source_scope.sources


def filter_skip(
    name: str,
    plan: SearchPlan,
    honours: frozenset[PlanFilter] = frozenset(),
    *,
    sources: bool = False,
) -> LegCoverage | None:
    """The skipped leg of section `name` when the request sets a literal or document
    filter outside `honours`, the ones the section applies, or a source filter the
    section does not honour: with `sources` it honours a filter's names and source kinds,
    never its key kinds, which keep the knowledge chunks that hold a key. It serves no
    hit the filter leaves out. None when it honours every one the request sets."""
    selection = plan.selection
    unsourced = selection is not None and (not sources or bool(selection.key_kinds))
    if plan.filters - honours or unsourced:
        return LegCoverage(leg=name, state="skipped", reason="filtered_out")
    return None


def time_skip(name: str, plan: SearchPlan) -> LegCoverage | None:
    """The skipped leg of a section that reads only what is held now, for a request at
    another time (`not_at_record_time`). None for a request of the present."""
    if plan.instants is not None:
        return LegCoverage(leg=name, state="skipped", reason="not_at_record_time")
    return None


def order_skip(name: str, plan: SearchPlan) -> LegCoverage | None:
    """The skipped leg of a section that ranks by relevance alone: `no_query` for a
    query with no word, `order_recent` for a search ordered by date. None otherwise."""
    if plan.listing:
        return LegCoverage(leg=name, state="skipped", reason="no_query")
    if plan.order == "recent":
        return LegCoverage(leg=name, state="skipped", reason="order_recent")
    return None


class Deadline(Protocol):
    """When the sections must have answered."""

    def left(self) -> float:
        """Seconds left; `math.inf` for no deadline."""
        ...


@dataclass(frozen=True)
class BudgetDeadline:
    """What is left of `op`'s latency budget less `reserve_s`, and never less than what is
    left of `min_window_s` from when it was made, after the request's preparation; with no
    request bound there is no deadline. Read again on every call, it never rises unless an
    operator changes the op's budget. The budget leaves out provider waits, one still in
    flight included, so its part stops falling during one; the window counts wall time, so
    while what is left of the window exceeds what is left of the budget less `reserve_s`,
    the deadline falls during a provider wait too, down to the budget's part."""

    op: str = "search.query"
    reserve_s: float = SEARCH_RESERVE_S
    min_window_s: float = SECTION_MIN_WINDOW_S
    made: float = field(default_factory=time.monotonic)

    def left(self) -> float:
        window = self.made + self.min_window_s - time.monotonic()
        return max(request_time_left_s(self.op) - self.reserve_s, window)


@dataclass(frozen=True)
class Earlier:
    """`deadline` brought forward by `by_s`: the deadline of the sections when a step
    after them must still answer by `deadline`."""

    deadline: Deadline
    by_s: float

    def left(self) -> float:
        return self.deadline.left() - self.by_s


@dataclass
class SectionResult:
    """One section's answer and its coverage leg."""

    name: str
    # The section as the payload carries it, or what `search_sections` finishes it from;
    # None for a section `applies` skipped.
    value: Any
    leg: LegCoverage
    withheld: dict[WithheldReason, int] = field(default_factory=dict)
    trimmed: dict[TrimmedReason, int] = field(default_factory=dict)
    sources: list[SourceCoverage] = field(default_factory=list)
    # The error the section raised: some are the call's answer rather than a leg's state.
    error: BaseException | None = None
    # Legs the section ran besides its own, listed after it: one per live source, or the
    # knowledge section's facet counts when they left items out, could not be read or ran
    # past the section's cut.
    legs: list[LegCoverage] = field(default_factory=list)
    # What those live legs served, for the answer's read receipts.
    live_legs: tuple[LegResult, ...] = ()
    # The coverage notes of what the section serves; a producer extends them with `add`.
    notes: CoverageNotes = field(default_factory=CoverageNotes)
    # The request options the section served otherwise than sent; the answer's `applied`.
    applied: list[Applied] = field(default_factory=list)
    # What the section's literal passes did, which its leg names once the answer-first
    # rules trimmed the answer; None for no literal.
    literal: LiteralOutcome | None = None
    # The passages `collapse_documents` folded into each of the section's document hits,
    # by hit ref, which the answer counts for the hits left after the trims.
    documents_folded: Mapping[str, int] = field(default_factory=dict)
    # The past-time block of a section read at the request's time, which the answer's
    # coverage merges; None for a read of the present.
    past: Coverage | None = None
    # Whether part of what the request's audience cost the section went uncounted, for a
    # section that counted it (`withheld`): its leg reads partly searched for the audience
    # then alone. None for a section that counted nothing, whose leg reads so whenever the
    # request lost a namespace to its audience.
    audience_lost: bool | None = None
    # What of its namespaces a section that answered did not read (`searched`).
    looked: Looked = field(default_factory=Looked)
    # The knowledge hits an open mark ranked lower, by (namespace, source_uri, chunk_idx):
    # the citation prior keeps their slots.
    lowered: frozenset[tuple[str, str, int]] = frozenset()


class Section(Protocol):
    name: str

    def applies(self, plan: SearchPlan) -> LegCoverage | None:
        """The skipped leg of a section that cannot answer `plan`, or None to run it."""
        ...

    async def run(self, plan: SearchPlan) -> SectionResult:
        """The section's answer and its leg: searched, or partly searched with the
        readable namespaces a limit left unread or, on memory, the vector search of the
        question ended before at a tier."""
        ...


_SECTIONS: dict[str, Section] = {}


def register_section(section: Section) -> None:
    """Add `section` to the sections every search runs, after those registered before
    it, which is the order of the answer's legs. A second section of a name raises; a
    module imported again replaces its own section in its place."""
    held = _SECTIONS.get(section.name)
    if held is not None and _origin(held) != _origin(section):
        raise ValueError(f"search section {section.name!r} is registered twice")
    _SECTIONS[section.name] = section


def _origin(section: Section) -> tuple[str, str]:
    return type(section).__module__, type(section).__qualname__


def failed(name: str, error: BaseException) -> SectionResult:
    """The result of section `name` that raised `error`: `cut_off` with reason `timeout`
    for a `TimeoutError` (its own bound ran out), else `unavailable` with the error's
    code. Its section shows `caller_text(error)`: a Loom error's code and text, any other
    error's kind alone. `note_dropped` names it in `degraded`."""
    state: LegState = "cut_off" if isinstance(error, TimeoutError) else "unavailable"
    reason = "timeout" if state == "cut_off" else error_code(error)
    leg = LegCoverage(leg=name, state=state, reason=reason)
    return SectionResult(name, {"error": caller_text(error), "results": []}, leg, error=error)


def note_dropped(results: Iterable[SectionResult]) -> None:
    """Name each of `results` that failed or that the deadline cut in `degraded`, as
    `loom_search: <leg>_leg_dropped` with its error or `deadline`. The text of an error
    that is not a Loom error can carry a statement or a server address, so it goes to the
    server log alone."""
    for result in results:
        if (error := result.error) is not None:
            degradations.partial("loom_search", f"{result.name}_leg_dropped", error)
            if not isinstance(error, LoomServerError):
                log.warning(
                    "loom_search: the %s leg failed: %s: %s",
                    result.name,
                    type(error).__name__,
                    error,
                )
        elif (result.leg.state, result.leg.reason) == ("cut_off", "deadline"):
            log.info("search.query: %s cut off at the deadline", result.name)
            degradations.partial("loom_search", f"{result.name}_leg_dropped", "deadline")


async def run_sections(plan: SearchPlan, deadline: Deadline) -> list[SectionResult]:
    """Run every section `plan` selects at once and wait for them until `deadline`.

    A section left out of `plan.sections` is not run and has no result. A section whose
    `applies` gives a skipped leg is not started, nor is any under a named set the
    caller reads none of (`filtered_out`). One still running at the deadline is
    cancelled and reported `cut_off` with reason `deadline`; one that raised is
    `failed`. A caller's cancellation cancels every section. Results come in the order
    the sections were registered."""
    results: dict[str, SectionResult] = {}
    runs: list[Section] = []
    none_readable = plan.named == ()
    for name, section in _SECTIONS.items():
        if name not in plan.sections:
            continue
        skipped = (
            LegCoverage(leg=name, state="skipped", reason="filtered_out")
            if none_readable
            else section.applies(plan)
        )
        if skipped is None:
            runs.append(section)
        else:
            results[name] = SectionResult(name, None, skipped)
    # A cancelled section's reads stop on the server too, not only its wait; each task
    # takes the deadline in its context (`cut_deadline`), so a wait in it bounds itself by
    # what is left, and the named set (`named_scope`), so its fan-out reads that set.
    named = named_scope(plan.org, plan.named)
    with ch.stops_when_cut(), cut_deadline.cut_by(deadline.left), named:
        tasks = {
            s.name: asyncio.create_task(_timed(s, plan), name=f"search.query.{s.name}")
            for s in runs
        }
    pending = await _wait_until(tasks.values(), deadline)
    for name, task in tasks.items():
        results[name] = _cut(name) if task in pending else _outcome(name, task)
    return [results[name] for name in _SECTIONS if name in results]


async def finish_section(
    result: SectionResult, step: Callable[[], Awaitable[SectionResult]], deadline: Deadline
) -> SectionResult:
    """`result` as `step` finishes it: the last step of a section, which waits until
    every section answered and answers the section's result, run as the sections run
    and under the same `deadline`. Cut there, the section is reported `cut_off` with
    reason `deadline`; an error the step raises is `failed`. The step starts at once, so
    one cut before its first wait still unwinds through its own handlers."""
    # The knowledge step's widened search reranks (`fanout._knowledge_section` through
    # `repo_docs.run_repo_search`), and a local reranker's slot wait reads this cut.
    with ch.stops_when_cut(), cut_deadline.cut_by(deadline.left):
        task = asyncio.eager_task_factory(
            asyncio.get_running_loop(),
            _settled(result, step),
            name=f"search.query.{result.name}",
        )
    pending = await _wait_until([task], deadline)
    return _cut(result.name) if pending else _outcome(result.name, task)


async def _wait_until(
    tasks: Collection[asyncio.Task[SectionResult]], deadline: Deadline
) -> set[asyncio.Task[SectionResult]]:
    """Wait for `tasks` until `deadline` (`cut_deadline.wait_before_cut`), then stop the
    ones still running and return them. A caller's cancellation stops every task and is
    raised: the wait leaves its tasks running."""
    try:
        pending = await cut_deadline.wait_before_cut(tasks, left=deadline.left)
    except BaseException:
        await _stop(tasks)
        raise
    await _stop(pending)
    return pending


async def _stop(tasks: Iterable[asyncio.Task[SectionResult]]) -> None:
    """Cancel `tasks` and give them `_CANCEL_WAIT_S` to unwind, bounded because a
    section stuck in a thread would hold an unbounded wait; the outcome of one still
    running then is taken when it ends, so its error is not reported as never
    retrieved."""
    tasks = list(tasks)
    for task in tasks:
        task.cancel()
    if running := [task for task in tasks if not task.done()]:
        await asyncio.wait(running, timeout=_CANCEL_WAIT_S)
    for task in tasks:
        task.add_done_callback(retrieve_task)


async def _timed(section: Section, plan: SearchPlan) -> SectionResult:
    began = time.monotonic()
    result = await section.run(plan)
    result.leg.ms = int((time.monotonic() - began) * 1000)
    return result


async def _settled(
    result: SectionResult, step: Callable[[], Awaitable[SectionResult]]
) -> SectionResult:
    began = time.monotonic()
    finished = await step()
    finished.leg.ms = (result.leg.ms or 0) + int((time.monotonic() - began) * 1000)
    return finished


def _outcome(name: str, task: asyncio.Task[SectionResult]) -> SectionResult:
    if task.cancelled():
        # Cancelled from inside the section, not by the deadline: the call's answer.
        return failed(name, asyncio.CancelledError())
    error = task.exception()
    return task.result() if error is None else failed(name, error)


def _cut(name: str) -> SectionResult:
    leg = LegCoverage(leg=name, state="cut_off", reason="deadline")
    return SectionResult(name, {"results": [], "cut_off": "deadline"}, leg)
