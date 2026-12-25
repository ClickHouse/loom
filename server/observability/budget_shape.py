"""The request shape a handler declares for its latency budget.

An operation's `budget_p99_ms` prices its default shape. Some requests are a
different shape of work under the same name — a `code.symbol` lookup ranked by
the change at hand reads the PR's files and every candidate's neighbourhood
where the bare lookup reads one row — and holding both to one number either
flags every ranked call or hides a slow bare one. The handler notes the shape
it served; the transport prices the request by
`Operation.shape_budgets_p99_ms[shape]` when the operation declares it, else
by the base budget. Request-scoped, like the ledger run and the consumer. The request's
in-flight entry resolves its budget again on each note (`inflight.resolve_budget`), so the
gauges read it against the budget its ledger row is held to.

A request that serves two priced shapes, each noted where its work runs, notes the
second with `note_costlier_budget_shape`, so it is held to the larger budget and not to
the shape noted last.
"""

from __future__ import annotations

from contextvars import ContextVar

from server.observability import inflight
from server.settings.catalog import OP_BUDGETS_P99_MS, OP_SHAPE_BUDGETS_P99_MS

_SHAPE_MAX = 32

budget_shape_var: ContextVar[str] = ContextVar("loom_budget_shape", default="")


def note_budget_shape(shape: object) -> None:
    """Declare the shape this request served ('' clears). Never raises."""
    try:
        budget_shape_var.set(str(shape or "").strip()[:_SHAPE_MAX])
        inflight.resolve_budget()
    except Exception:  # noqa: BLE001 — telemetry never fails a request
        pass


def note_costlier_budget_shape(op_name: str, shape: str) -> None:
    """Declare `shape` unless the shape this request declared already is priced higher
    for `op_name` (`OP_SHAPE_BUDGETS_P99_MS`, a shape it does not price at its base
    budget), so the request is held to the larger of the two budgets."""
    base = OP_BUDGETS_P99_MS.get(op_name, 0)
    priced = OP_SHAPE_BUDGETS_P99_MS.get(op_name, {})
    if priced.get(shape, base) >= priced.get(current_budget_shape(), base):
        note_budget_shape(shape)


def current_budget_shape() -> str:
    return budget_shape_var.get()


__all__ = [
    "budget_shape_var",
    "current_budget_shape",
    "note_budget_shape",
    "note_costlier_budget_shape",
]
