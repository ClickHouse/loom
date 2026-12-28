"""The search leg a statement serves, what each leg run read, and the `loom.search.*`
instruments of the legs.

`search_leg(name)` opens a leg run for its block. Every statement sent inside it, and in
the tasks started inside it, adds its response summary to the run's `LegWork`
(`ch_request_cost.note_result_summary`) and ends its `log_comment` with
`leg:<name>:<search>` (`ch.statement_settings`), after the op and the request id that
readers split off. `<search>` is the request's nonce, so the CPU probe sums one search's
statements of a leg from `system.query_log`. A task copies its context when it is
created, so `asyncio.gather` over leg coroutines wraps each one (`in_leg`): a block
entered around the gather would end before the tasks run.
"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

from server.core import diagnostics, request_work

SearchLeg = Literal[
    "knowledge_vector",
    "knowledge_lexical",
    # A document search under a literal filter (`contains`, every word) or the literal
    # leg: the literal predicate decides what its statements read.
    "knowledge_literal",
    "memory_vector",
    "memory_lexical",
]
SEARCH_LEGS: tuple[SearchLeg, ...] = get_args(SearchLeg)
Tier = Literal["warm", "cold"]

# Bytes one leg run read: 64 KiB to 4 GiB, by fours. The default boundaries end at 10,000.
_RESCORE_BYTES_BOUNDS = tuple(4**n for n in range(8, 17))


def _search() -> str:
    """The request's nonce, which every statement of the request shares; a fresh one
    outside a request."""
    bag = request_work.current()
    return bag.ch_nonce if bag is not None else secrets.token_hex(4)


@dataclass
class LegWork:
    """What one run of a search leg read, from its statements' response summaries."""

    leg: SearchLeg
    # What the CPU probe sums one search's statements of the leg by.
    search: str = field(default_factory=_search)
    statements: int = 0
    # The statements whose summary carried their server time.
    timed: int = 0
    read_bytes: int = 0
    slowest_ms: float = 0.0

    def note(self, summary: Mapping[str, Any]) -> None:
        """Add one statement's `X-ClickHouse-Summary`: its `read_bytes` and its server
        time, `elapsed_ns`, when it carries one."""
        self.statements += 1
        self.read_bytes += max(request_work.summary_int(summary.get("read_bytes")) or 0, 0)
        elapsed_ns = request_work.summary_int(summary.get("elapsed_ns"))
        if elapsed_ns is not None:
            self.timed += 1
            self.slowest_ms = max(self.slowest_ms, max(elapsed_ns, 0) / 1e6)

    def tier(self) -> Tier | None:
        """`cold` once a statement's server time reached `vector_cold_read_ms`, else
        `warm`; None before any statement answered with its server time."""
        from server.settings import settings

        if not self.timed:
            return None
        return "cold" if self.slowest_ms >= settings.vector_cold_read_ms else "warm"


def colder(tiers: Iterable[Tier | str | None]) -> Tier | None:
    """The tier of reads merged into one answer: `cold` when one of them is, `warm` when
    one is measured, None when none is."""
    known = {tier for tier in tiers if tier}
    if "cold" in known:
        return "cold"
    return "warm" if known else None


# The leg run of the current context. Work shared beyond one search clears it
# (`ch.shared_work`, `ch.shared_context`).
RUN: ContextVar[LegWork | None] = ContextVar("loom_search_leg", default=None)


@contextmanager
def search_leg(leg: SearchLeg) -> Iterator[LegWork]:
    """A run of `leg` for the block: the statements sent inside it name the leg and add
    to the `LegWork` it yields. A run inside another replaces it for its block."""
    work = LegWork(leg)
    token = RUN.set(work)
    try:
        yield work
    finally:
        RUN.reset(token)


async def in_leg[T](leg: SearchLeg, aw: Awaitable[T]) -> T:
    """`aw` awaited as a run of `leg`, for a coroutine handed to a gather."""
    with search_leg(leg):
        return await aw


def comment_word() -> str:
    """`leg:<name>:<search>` for a statement sent inside a leg run, else ''."""
    work = RUN.get()
    return f"leg:{work.leg}:{work.search}" if work is not None else ""


def note(summary: Mapping[str, Any]) -> None:
    """Add a statement's response summary to the current leg run, if any. Kept under
    private work too: the tier answers the caller whose statements they are. Never
    raises."""
    work = RUN.get()
    if work is None:
        return
    try:
        work.note(summary)
    except Exception:  # noqa: BLE001 — telemetry must never fail a search
        pass


_INSTRUMENTS: dict[str, Any] = {}


def _instrument(name: str, make: str, **kwargs: Any) -> Any:
    if name not in _INSTRUMENTS:
        from opentelemetry import metrics

        meter = metrics.get_meter("loom.search")
        _INSTRUMENTS[name] = getattr(meter, make)(name=name, **kwargs)
    return _INSTRUMENTS[name]


def record_rescore_bytes(work: LegWork) -> None:
    """One `loom.search.rescore_bytes` observation for a vector leg run that read: the
    copy's codes and the vectors it rescored, the scanned rows, and the rows read at the
    page's keys. Nothing under private work, or for a run with no summary. Never
    raises."""
    if not work.statements or not diagnostics.public_diagnostics():
        return
    try:
        _instrument(
            "loom.search.rescore_bytes",
            "create_histogram",
            description="Bytes one run of a document search's vector leg read, by leg "
            "(knowledge_vector|knowledge_literal): codes, rescored vectors and the rows "
            "read at its hits' keys",
            unit="By",
            explicit_bucket_boundaries_advisory=_RESCORE_BYTES_BOUNDS,
        ).record(work.read_bytes, attributes={"leg": work.leg})
    except Exception:  # noqa: BLE001 — telemetry must never fail a search
        pass


def count_lexical_capped() -> None:
    """One `loom.search.lexical_capped` count for the request: a search whose keyword
    ranking read a sample of a namespace's postings, counted once however many of the
    request's searches did (`request_work.count_once`). Never raises."""
    if not request_work.count_once("loom.search.lexical_capped"):
        return
    try:
        _instrument(
            "loom.search.lexical_capped",
            "create_counter",
            description="Searches whose keyword ranking read a sample: a needed word held "
            "more postings in a namespace than knowledge_bm25_capped_blocks_max blocks",
            unit="{search}",
        ).add(1)
    except Exception:  # noqa: BLE001 — telemetry must never fail the search
        pass


__all__ = [
    "RUN",
    "SEARCH_LEGS",
    "LegWork",
    "SearchLeg",
    "Tier",
    "colder",
    "comment_word",
    "count_lexical_capped",
    "in_leg",
    "note",
    "record_rescore_bytes",
    "search_leg",
]
