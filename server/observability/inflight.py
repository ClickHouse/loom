"""Requests, answers and live legs in flight in this process, and how long each has run
against its budget.

- A request's age is its Loom time: its wall time less its waits on model providers, live
  upstreams and gates, which its op's budget does not price. Its budget is the one its op
  holds it to (`budgets.effective_budget_ms`), which a long-poll's wait extends.
- An answer's age is its wall time, from admission until its slot is given back, against
  `assistant_answer_ttl_s`.
- A live leg's age is its wall time against its deadline.

`register` exports, per `kind` and `loom.transport`, the oldest age, the count and the
largest age-to-budget ratio; `LoomStuckWork` fires on the ratio. Each entry logs one warning
the first time a reading finds it at twice its budget, naming the kind, the op and the
request id, so stuck work shows while it runs and not only in the row it writes when it
ends. Private work opens no entry, and a request whose bag is marked mirrored is left out.
The registry holds this process's work only.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Final, Literal, get_args

from opentelemetry.metrics import Observation

from server.core.diagnostics import codes_only
from server.core.logging_config import request_id_var
from server.core.request_work import RequestWork

log = logging.getLogger(__name__)

InflightKind = Literal["request", "answer", "live_leg"]
KINDS: Final[tuple[InflightKind, ...]] = get_args(InflightKind)
STUCK_LOG_RATIO: Final = 2.0  # not a setting: the chart's default stuckWorkBudgetFactor


@dataclass(eq=False, slots=True)
class Entry:
    """One unit of work in flight, registered until `close`."""

    kind: InflightKind
    transport: str  # http, mcp or other: `metrics.TRANSPORTS`
    # A `time.perf_counter()` reading, the clock of `RequestWork.provider_since`, so
    # `age_s` subtracts readings of one clock.
    started: float
    budget_s: float | None  # None: no budget, so no ratio
    work: RequestWork | None = None  # a request's bag: its waits and its mirror mark
    op: str = ""  # a request's op, once its call resolves it
    request_id: str = ""
    closed: bool = False
    logged: bool = False  # its stuck line was written

    def close(self) -> None:
        """Unregister the entry; a second call does nothing."""
        with _lock:
            _entries.discard(self)
            self.closed = True

    def age_s(self, now: float) -> float:
        """Seconds run at `now`: a request's Loom time, else the wall time. The bag's
        floats are read without its lock; a torn read costs one sample."""
        wall = now - self.started
        w = self.work
        if w is None:
            return max(0.0, wall)
        waited_ms = w.provider_wait_ms + w.gate_wait_ms
        if w.provider_calls > 0:
            waited_ms += (now - w.provider_since) * 1000.0
        return max(0.0, wall - waited_ms / 1000.0)

    def private(self) -> bool:
        return self.work is not None and self.work.mirror_marked


@dataclass(frozen=True, slots=True)
class Reading:
    count: int = 0
    oldest_age_s: float = 0.0
    max_ratio: float = 0.0


_lock = threading.Lock()
_entries: set[Entry] = set()
# The entry of the request this context runs, which its call's hooks update.
_request: ContextVar[Entry | None] = ContextVar("loom_inflight_request", default=None)


def _transport(value: str) -> str:
    return value if value in ("http", "mcp") else "other"


def open_entry(kind: InflightKind, *, transport: str, budget_s: float | None) -> Entry | None:
    """Register work in flight until its entry is closed; None under private work, which
    exports no gauge. A request's id is noted once its transport binds it (`note_request`):
    a batch's earlier entry still holds the context's."""
    if codes_only():
        return None
    entry = Entry(
        kind,
        _transport(transport),
        time.perf_counter(),
        budget_s if budget_s and budget_s > 0 else None,
        request_id="" if kind == "request" else request_id_var.get() or "",
    )
    with _lock:
        _entries.add(entry)
    return entry


@contextlib.contextmanager
def track(
    kind: InflightKind, transport: str, budget_s: float | None = None
) -> Iterator[Entry | None]:
    """The block registered as work in flight, closed however it ends. A request's entry is
    the one this module's hooks update inside the block."""
    entry = open_entry(kind, transport=transport, budget_s=budget_s)
    token = _request.set(entry) if kind == "request" else None
    try:
        yield entry
    finally:
        if token is not None:
            _request.reset(token)
        if entry is not None:
            entry.close()


def _open_request() -> Entry | None:
    entry = _request.get()
    return entry if entry is not None and not entry.closed else None


def attach_work(bag: RequestWork) -> None:
    """The request's bag, whose waits its age leaves out."""
    if (entry := _open_request()) is not None:
        entry.work = bag


def note_request(request_id: str) -> None:
    """The request's id, once its transport binds it, for the stuck line."""
    if (entry := _open_request()) is not None:
        entry.request_id = request_id


def set_budget(op_name: str) -> None:
    """The request's budget once its op is known: the one the request is held to
    (`budgets.effective_budget_ms`: overrides, consumer, `latency_budget_multiplier`). A
    label that names no op changes nothing."""
    entry = _open_request()
    if entry is None:
        return
    from server.observability.budgets import effective_budget_ms
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME.get(op_name)
    if op is None:
        return
    ms = effective_budget_ms(op.name, op.budget_p99_ms)
    entry.budget_s = ms / 1000.0 if ms > 0 else None
    entry.op = op.name


def extend(seconds: float) -> None:
    """A long-poll's wait is not Loom work: the request's budget gains it."""
    entry = _open_request()
    if entry is not None and entry.budget_s is not None and seconds > 0:
        entry.budget_s += seconds


def end_request() -> None:
    """Close the request's entry: its answer's entry tracks the call from here."""
    if (entry := _request.get()) is not None:
        entry.close()


def snapshot(now: float | None = None) -> dict[tuple[str, str], Reading]:
    """Every (kind, transport) pair, zero when none is in flight, so each series is
    continuous. Logs the stuck line of each entry it first finds at `STUCK_LOG_RATIO`."""
    from server.observability.metrics import TRANSPORTS

    t = time.perf_counter() if now is None else now
    with _lock:
        live = [e for e in _entries if not e.closed]
    # count, oldest age, largest ratio
    found: dict[tuple[str, str], list[float]] = {
        (kind, transport): [0, 0.0, 0.0] for kind in KINDS for transport in TRANSPORTS
    }
    for e in live:
        if e.private():
            continue
        age = e.age_s(t)
        ratio = age / e.budget_s if e.budget_s else 0.0
        if ratio >= STUCK_LOG_RATIO and not e.logged:
            e.logged = True
            log.warning(
                "work in flight at %.1f times its budget: kind=%s op=%s request=%s "
                "age_s=%.0f budget_s=%.0f",
                ratio,
                e.kind,
                e.op or "-",
                e.request_id or "-",
                age,
                e.budget_s,
            )
        cell = found[(e.kind, e.transport)]
        cell[0] += 1
        cell[1] = max(cell[1], age)
        cell[2] = max(cell[2], ratio)
    return {key: Reading(int(n), oldest, ratio) for key, (n, oldest, ratio) in found.items()}


def register(meter: Any) -> None:
    """Three observable gauges (called from `metrics.init_domain_metrics`)."""

    def observe(field: str) -> Callable[[Any], Iterable[Observation]]:
        def callback(_options: Any) -> Iterable[Observation]:
            try:
                return [
                    Observation(getattr(r, field), {"kind": kind, "loom.transport": transport})
                    for (kind, transport), r in snapshot().items()
                ]
            except Exception:  # noqa: BLE001 — a gauge read must not fail the export
                return []

        return callback

    meter.create_observable_gauge(
        name="loom.inflight.oldest_age_s",
        unit="s",
        callbacks=[observe("oldest_age_s")],
        description="Age of the oldest request (Loom time), answer or live leg in flight, "
        "by kind and loom.transport",
    )
    meter.create_observable_gauge(
        name="loom.inflight.count",
        unit="{call}",
        callbacks=[observe("count")],
        description="Requests, answers and live legs in flight, by kind and loom.transport",
    )
    meter.create_observable_gauge(
        name="loom.inflight.oldest_budget_ratio",
        unit="1",
        callbacks=[observe("max_ratio")],
        description="Largest age-to-budget ratio among the work in flight, by kind and "
        "loom.transport; LoomStuckWork fires on it",
    )
