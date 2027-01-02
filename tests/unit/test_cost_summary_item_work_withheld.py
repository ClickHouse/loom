"""cost.summary leaves out, for a caller who does not read a mirror's spend, the rows of a
per-item source's other work on its items, as it leaves out its decision mining runs
(`test_cost_summary_mining_withheld.py`): a re-derivation's call booked to it and a source
worker's calls that proved its turn, booked unmarked before such rows were marked, and
those rows of an id the registry does not hold or of no source. An org admin of the org
reads them, and complete namespace-day totals count them. The statements run on
clickhouse-local against the production table definitions."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.domain import mining
from server.memory.domain.decision_rederive import OPERATION as REDERIVE
from tests.fixtures.ledger_rows import event_row
from tests.unit.test_cost_summary_mining_withheld import (
    DOCS_PER_ITEM,
    DOCS_SHARED,
    GONE,
    PER_ITEM,
    SHARED,
    TODAY,
    _Recording,
    _summary,
    sql_test,
)
from tests.unit.test_cost_summary_mining_withheld import registry as registry  # the fixture

NOW = datetime.now(UTC)
STORED = "knowledge.source.worker.stored"
CLAIM = "knowledge.source.worker.claim"


def _rederived(source_id: str, cost: float) -> dict[str, Any]:
    return event_row(
        ts=NOW,
        agent="-",
        operation=REDERIVE,
        kind="worker",
        request_id="",
        args={"source_id": source_id, "removal_id": "rm-1"},
        upstream_cost_usd=cost,
    )


def _called(operation: str, source_id: str | None, latency_ms: int) -> dict[str, Any]:
    """A source worker's call, booked to `source_id` (None: a call that proved no turn)."""
    return event_row(
        ts=NOW,
        agent="source-worker",
        operation=operation,
        args={} if source_id is None else {"source_id": source_id},
        latency_ms=latency_ms,
    )


# team-a's rows: a search call; a re-derivation's call booked to the per-item source, to
# the shared one and to an id the registry no longer holds; `stored` calls of the per-item
# source's turn and of the shared one's; and a claim that started no turn.
LEDGER = (
    event_row(ts=NOW, operation="memory.search", upstream_cost_usd=1.0),
    _rederived(PER_ITEM, 0.5),
    _rederived(SHARED, 0.25),
    _rederived(GONE, 0.125),
    _called(STORED, PER_ITEM, 900),
    _called(STORED, SHARED, 30),
    _called(CLAIM, None, 20),
)


def _rows(out: Any, key: str) -> dict[Any, tuple[int, float]]:
    return {getattr(r, key): (r.ops, r.cost_usd) for r in out.rows}


@sql_test
def test_by_source_a_viewer_reads_no_per_item_source_s_other_work(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    """Fails when a viewer grouped by source is shown a per-item source's re-derivation
    spend or its worker's calls, with their timing, or the rows of an id the registry does
    not hold or of no source."""
    out, held = _summary(monkeypatch, ["source", "day"], ch=_Recording(LEDGER))
    assert _rows(out, "source") == {"": (1, 1.0), SHARED: (2, 0.25)}
    assert (out.total_ops, out.total_cost_usd) == (3, 1.25)
    # The shared source's one `stored` call is the slowest of its rows.
    assert max(r.latency_p99_ms for r in out.rows if r.source == SHARED) <= 30
    assert held
    assert registry == [["team-a"]]


@sql_test
@pytest.mark.parametrize("operation", [REDERIVE, STORED, None], ids=["rederive", "stored", "all"])
def test_by_operation_a_viewer_s_summary_leaves_the_rows_out_of_rows_and_totals(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]], operation: str | None
) -> None:
    """The roll-up's summary reads the operations from the events beside it, filtered or
    not: the same rows are left out."""
    out, held = _summary(monkeypatch, ["operation"], operation=operation, ch=_Recording(LEDGER))
    shown = {"memory.search": (1, 1.0), REDERIVE: (1, 0.25), STORED: (1, 0.0)}
    assert _rows(out, "operation") == (
        shown if operation is None else {operation: shown[operation]}
    )
    assert held


@sql_test
def test_an_org_admin_reads_every_row_and_complete_totals_count_them(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    out, held = _summary(monkeypatch, ["operation"], org_admin=True, ch=_Recording(LEDGER))
    assert _rows(out, "operation") == {
        "memory.search": (1, 1.0),
        REDERIVE: (3, 0.875),
        STORED: (2, 0.0),
        CLAIM: (1, 0.0),
    }
    assert held  # as every summary: its reads test each row for labels
    assert registry == []
    totals, held = _summary(monkeypatch, ["namespace", "day"], ch=_Recording(LEDGER))
    assert [(r.namespace, r.day, r.ops, r.cost_usd) for r in totals.rows] == [
        ("team-a", TODAY, 7, 1.875)
    ]
    assert held  # as every summary: its reads test each row for labels


# A decision of team-a whose remaining documents are team-docs': its re-derivation is
# booked in team-a to a source registered in team-docs, or to team-docs' uploads when the
# documents are uploads alone, or to no source when each names a source no longer held.
DOCS_UPLOADS = mining.uploads_source_id("acme", "team-docs")
ELSEWHERE = (
    event_row(ts=NOW, operation="memory.search", upstream_cost_usd=1.0),
    _rederived(DOCS_SHARED, 0.25),
    _rederived(DOCS_PER_ITEM, 0.5),
    _rederived(DOCS_UPLOADS, 0.125),
    _rederived("", 0.0625),
)


@sql_test
@pytest.mark.parametrize("group_by", [["source"], ["operation"]])
def test_a_re_derivation_is_judged_by_its_source_wherever_it_is_registered(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]], group_by: list[str]
) -> None:
    """Fails when a viewer's summary leaves out a re-derivation booked to a shared source
    of the namespace the decision's documents are in, or to that namespace's uploads,
    though neither is registered in the summary's namespace; or shows one booked to a
    per-item source there, or to no source."""
    out, held = _summary(monkeypatch, group_by, ch=_Recording(ELSEWHERE))
    if group_by == ["source"]:
        assert _rows(out, "source") == {
            "": (1, 1.0),
            DOCS_SHARED: (1, 0.25),
            DOCS_UPLOADS: (1, 0.125),
        }
    else:
        assert _rows(out, "operation") == {"memory.search": (1, 1.0), REDERIVE: (2, 0.375)}
    assert (out.total_ops, out.total_cost_usd) == (3, 1.375)
    assert held
    assert registry == [["team-a"]]


def test_the_cut_covers_every_source_worker_call_that_proves_a_turn() -> None:
    """Fails when an operation of the source worker's turn, each of which books to the
    source whose turn it proved and is marked for a per-item source, is not among the
    operations a viewer's summary judges by source."""
    from server.operations.registry import OPERATIONS_BY_NAME

    worker_calls = {
        name for name in OPERATIONS_BY_NAME if name.startswith("knowledge.source.worker.")
    }
    assert worker_calls
    assert worker_calls <= set(mining.ITEM_WORK_OPERATIONS)
