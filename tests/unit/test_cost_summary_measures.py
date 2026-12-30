"""cost.summary reads its measures only when asked, over the summary's own scope, and
prices the read as the `measures` shape. Grouped by namespace each row holds its
namespace's storage, index memory and CPU seconds, and a namespace that holds bytes but
made no call gains a row of zero ops; the totals sum them, the CPU with each call once
whatever the grouping, from the same read. With a unit price set every row and
the total that hold a priced measure carry an estimate, and the answer says so."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Any

import pytest

from server.auth import context
from server.core import request_work
from server.core.event_source import STORE_PARTS_WITHHELD
from server.insights.api.models_cost import (
    CostSummaryInput,
    CostSummaryOutput,
    GroupDim,
    Measure,
)
from server.insights.app import cost as h
from server.insights.domain.usage_measures import GIB
from server.insights.store import cost as cost_store
from server.insights.store import usage_measures
from server.observability.budget_shape import current_budget_shape
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.nesting_transports import wire

FROM, TO = date(2026, 3, 1), date(2026, 3, 30)


def _row(**dims: Any) -> dict[str, Any]:
    return {
        **dims,
        "ops": 2,
        "errors": 0,
        "tokens": 10,
        "embed_tokens": 0,
        "cost_usd": 0.5,
        "lat_q": [1.0, 2.0, 3.0],
        "unpriced_ops": 0,
        "primary_ops": 2,
        "primary_errors": 0,
        "primary_unpriced_ops": 0,
    }


class _Reads:
    """The store's reads, each recorded: the ledger rows, storage, CPU and its first day,
    and the org's ledger retention, none set unless a test sets `retention`, and raising
    `retention_error` when a test sets it. `counted_from` is the compute statement's first
    day, or "no statement" when none ran."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.rows = rows
        self.retention: tuple[int, datetime | None] = (0, None)
        self.logged_from: date | None = date(2026, 3, 10)
        self.counted_from: date | None | str = "no statement"
        self.retention_error: Exception | None = None
        monkeypatch.setattr(h.registration, "ledger_retention", self.ledger_retention)
        monkeypatch.setattr(h, "get_client", lambda: object())
        monkeypatch.setattr(cost_store, "summary_rows", self.summary_rows)
        monkeypatch.setattr(cost_store, "ask_cache_totals", self.cache_totals)
        monkeypatch.setattr(usage_measures, "storage_by_namespace", self.storage)
        monkeypatch.setattr(usage_measures, "compute_rows", self.compute)
        monkeypatch.setattr(usage_measures, "compute_from", self.compute_from)
        monkeypatch.setattr(h, "_index_memory", self.index)

    async def summary_rows(self, where: str, params: dict[str, Any], **kw: Any) -> list[Any]:
        self.calls.append(("rows", kw["dims"]))
        return [dict(r) for r in self.rows]

    async def cache_totals(self, where: str, params: dict[str, Any], **_: Any) -> tuple[int, float]:
        return 0, 0.0

    async def storage(self, org: str, scope_sql: str, scope_args: dict[str, Any], **_: Any) -> Any:
        self.calls.append(("storage", (scope_sql, scope_args)))
        return {"team-a": 3 * GIB}

    async def compute(
        self,
        where: str,
        params: dict[str, Any],
        *,
        dims: list[str],
        of_rows: list[dict[str, Any]],
        org_admin: bool,
        counted_from: date | None,
        **_: Any,
    ) -> Any:
        self.calls.append(("compute", list(dims)))
        self.org_admin = org_admin
        self.counted_from = counted_from
        assert of_rows == self.rows  # the summary's own rows bound the read
        # A call in every row, counted once in the total.
        return [{**{d: r.get(d) for d in dims}, "compute_cpu_s": 6.0} for r in of_rows], 6.0

    async def compute_from(self, from_date: date, to_date: date, **_: Any) -> date | None:
        self.calls.append(("compute_from", (from_date, to_date)))
        return self.logged_from

    async def ledger_retention(self, org: str, **_: Any) -> tuple[int, datetime | None]:
        self.calls.append(("retention", org))
        if self.retention_error is not None:
            raise self.retention_error
        return self.retention

    async def index(self, org: str, namespace: str | None, scope: Any) -> dict[str, int]:
        self.calls.append(("index", namespace))
        return {"team-a": GIB // 2}


def _summary(group_by: list[GroupDim], **kw: Any) -> tuple[CostSummaryOutput, str]:
    inp = CostSummaryInput(
        org="acme", namespace="team-a", from_date=FROM, to_date=TO, group_by=group_by, **kw
    )

    async def go() -> tuple[CostSummaryOutput, str]:
        return await h.handle_cost_summary(inp), current_budget_shape()

    return asyncio.run(go())


ALL: list[Measure] = ["storage", "index_memory", "compute"]


def test_a_summary_without_measures_reads_none(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _Reads(monkeypatch, [_row(namespace="team-a")])
    out, shape = _summary(["namespace"])
    assert [c[0] for c in reads.calls] == ["rows"]
    (row,) = out.rows
    assert (row.storage_bytes, row.index_memory_bytes, row.compute_cpu_s) == (None, None, None)
    assert (out.total_storage_bytes, out.total_compute_cpu_s, out.estimated) == (None, None, False)
    assert shape == ""


def test_by_namespace_each_row_holds_its_measures_unpriced(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _Reads(monkeypatch, [_row(namespace="team-a")])
    out, shape = _summary(["namespace"], measures=ALL)
    assert shape == "measures"
    assert ("storage", (" AND namespace = {ns:String}", {"ns": "team-a"})) in reads.calls
    assert ("index", "team-a") in reads.calls
    (row,) = out.rows
    assert (row.storage_bytes, row.index_memory_bytes, row.compute_cpu_s) == (
        3 * GIB,
        GIB // 2,
        6.0,
    )
    assert row.estimated_cost_usd is None
    assert (out.total_storage_bytes, out.total_index_memory_bytes, out.total_compute_cpu_s) == (
        3 * GIB,
        GIB // 2,
        6.0,
    )
    assert (out.estimated, out.total_estimated_cost_usd) == (False, None)
    assert out.compute_from == date(2026, 3, 10)


def test_by_namespace_org_wide_a_namespace_of_bytes_and_no_call_reads_a_zero_op_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Reads(monkeypatch, [_row(namespace="team-a")])

    async def storage(org: str, scope_sql: str, scope_args: dict[str, Any], **_: Any) -> Any:
        assert scope_args == {"ns_list": ["team-a", "team-b"]}  # the caller's scope
        return {"team-a": 3 * GIB, "team-b": GIB}

    scope = context.OrgScopeFilter(
        accessible=True,
        where=" AND namespace IN {ns_list:Array(String)}",
        params={"ns_list": ["team-a", "team-b"]},
        names=("team-a", "team-b"),
    )

    async def resolve_org_scope(org: str) -> context.OrgScopeFilter:
        return scope

    monkeypatch.setattr(usage_measures, "storage_by_namespace", storage)
    monkeypatch.setattr(context, "resolve_org_scope", resolve_org_scope)
    inp = CostSummaryInput(
        org="acme", from_date=FROM, to_date=TO, group_by=["namespace"], measures=ALL
    )
    out = asyncio.run(h.handle_cost_summary(inp))
    by_ns = {
        r.namespace: (r.ops, r.unpriced_ops, r.storage_bytes, r.index_memory_bytes, r.compute_cpu_s)
        for r in out.rows
    }
    assert by_ns == {
        "team-a": (2, 0, 3 * GIB, GIB // 2, 6.0),
        "team-b": (0, 0, GIB, 0, 0.0),
    }
    assert (out.total_ops, out.total_storage_bytes) == (2, 4 * GIB)


def test_unit_prices_put_an_estimate_on_each_row_and_the_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "cost_unit_price_storage_gib_month", 0.25)
    monkeypatch.setattr(settings, "cost_unit_price_index_memory_gib_month", 2.0)
    monkeypatch.setattr(settings, "cost_unit_price_cpu_s", 0.01)
    _Reads(monkeypatch, [_row(namespace="team-a")])
    out, _ = _summary(["namespace"], measures=ALL)
    # 30 days is one month: 3 GiB at 0.25, half a GiB at 2.0, and 6 CPU seconds at 0.01.
    expected = 3 * 0.25 + 0.5 * 2.0 + 6 * 0.01
    (row,) = out.rows
    assert row.estimated_cost_usd == pytest.approx(expected)
    assert out.total_estimated_cost_usd == pytest.approx(expected)
    assert out.estimated is True
    # The ledger's own spend is untouched.
    assert out.total_cost_usd == 0.5


def test_rows_that_overlap_total_their_cpu_once_from_the_same_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_row(model="gpt-4.1-mini"), _row(model="text-embedding-3-large")])
    out, _ = _summary(["model"], measures=["compute"])
    assert [c for c in reads.calls if c[0] == "compute"] == [("compute", ["model"])]
    assert [r.compute_cpu_s for r in out.rows] == [6.0, 6.0]
    assert out.total_compute_cpu_s == 6.0
    # Asked for compute alone: no storage or index read, and no size on any row.
    assert not any(c[0] in ("storage", "index") for c in reads.calls)
    assert out.total_storage_bytes is None


def test_a_price_no_measure_of_a_row_holds_puts_no_estimate_on_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "cost_unit_price_storage_gib_month", 0.25)
    _Reads(monkeypatch, [_row(bot="triage-bot")])
    # By bot no row holds a size: only the totals hold the scope's storage.
    out, _ = _summary(["bot"], measures=["storage", "compute"])
    (row,) = out.rows
    assert (row.storage_bytes, row.compute_cpu_s, row.estimated_cost_usd) == (None, 6.0, None)
    assert out.total_estimated_cost_usd == pytest.approx(3 * 0.25)
    assert out.estimated is True
    # Compute alone, with the storage price only: nothing is priced anywhere.
    out, _ = _summary(["bot"], measures=["compute"])
    assert (out.rows[0].estimated_cost_usd, out.total_estimated_cost_usd) == (None, None)
    assert out.estimated is False


def test_the_measures_shape_has_its_own_budget() -> None:
    op = OPERATIONS_BY_NAME["cost.summary"]
    assert op.shape_budgets_p99_ms["measures"] > op.budget_p99_ms


@pytest.mark.parametrize(
    ("org_admin", "group_by", "admin_read"),
    [
        pytest.param(True, ["operation"], True, id="org-admin"),
        pytest.param(False, ["namespace", "day"], False, id="namespace-day-totals"),
        pytest.param(False, ["operation"], False, id="by-operation"),
    ],
)
def test_only_an_org_admin_reads_the_compute_of_marked_and_held_calls(
    monkeypatch: pytest.MonkeyPatch,
    org_admin: bool,
    group_by: list[GroupDim],
    admin_read: bool,
) -> None:
    """The compute read counts marked calls and calls that held their store parts back
    only for an org admin of the org. The namespace-day totals, which fold a marked
    call's ops, tokens and cost in for other callers, fold in none of its compute: its
    statements' work goes to no other reader, and a held call's depends on rows its caller
    may not be admitted to, so a viewer could difference such a total around one call. A
    compute read that follows the marked spend's reach fails the second case."""
    monkeypatch.setattr(h, "_org_admin", lambda org: org_admin)
    values = {"namespace": "team-a", "day": FROM, "operation": "memory.ask"}
    reads = _Reads(monkeypatch, [_row(**{d: values[d] for d in group_by})])
    _summary(group_by, measures=["compute"])
    assert reads.org_admin is admin_read


@pytest.mark.parametrize(
    ("org_admin", "retention", "logged_from", "counted_from", "compute_from"),
    [
        pytest.param(False, (0, None), date(2026, 3, 10), None, date(2026, 3, 10), id="kept"),
        pytest.param(
            False, (5, None), date(2026, 3, 10), date(2026, 3, 27), date(2026, 3, 27), id="5-days"
        ),
        pytest.param(
            False,
            (0, datetime(2026, 3, 20, 8)),
            date(2026, 3, 10),
            date(2026, 3, 22),
            date(2026, 3, 22),
            id="lengthened",
        ),
        # The first day kept is past the window: no statement runs.
        pytest.param(
            False, (1, None), date(2026, 3, 10), "no statement", date(2026, 3, 31), id="1-day"
        ),
        pytest.param(False, (5, None), None, date(2026, 3, 27), None, id="log-holds-none"),
        pytest.param(True, (5, None), date(2026, 3, 10), None, date(2026, 3, 10), id="org-admin"),
    ],
)
def test_a_viewers_compute_starts_where_the_orgs_ledger_retention_allows(
    monkeypatch: pytest.MonkeyPatch,
    org_admin: bool,
    retention: tuple[int, datetime | None],
    logged_from: date | None,
    counted_from: date | None | str,
    compute_from: date | None,
) -> None:
    """For a caller who is not an org admin, compute counts no statement before the first
    day the org's ledger retention still covers (here on the 30th of March), and
    `compute_from` names the later of that day and the query log's first: a held call
    whose row retention dropped would otherwise count again under a call sent with its
    id. When that day is past the window no statement runs and the total is 0. An org
    admin's read does not read the retention."""
    monkeypatch.setattr(h, "_org_admin", lambda org: org_admin)
    monkeypatch.setattr(h, "naive_utc_now", lambda: datetime(2026, 3, 30, 12))
    reads = _Reads(monkeypatch, [_row()])
    reads.retention, reads.logged_from = retention, logged_from
    out, _ = _summary([], measures=["compute"])
    assert (reads.counted_from, out.compute_from) == (counted_from, compute_from)
    assert out.total_compute_cpu_s == (0.0 if counted_from == "no statement" else 6.0)
    assert (("retention", "acme") in reads.calls) is not org_admin


def test_a_viewers_compute_fails_when_the_orgs_ledger_retention_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A viewer's compute counts no day the org's ledger retention may have dropped, so a
    retention read that fails fails the summary, and no compute statement runs: counting
    from the query log's first day would count a held call whose row retention dropped. A
    fallback that reads the failure as no retention fails this."""
    monkeypatch.setattr(h, "_org_admin", lambda org: False)
    reads = _Reads(monkeypatch, [_row()])
    reads.retention_error = ConnectionError("the retention read failed")
    with pytest.raises(ConnectionError, match="the retention read failed"):
        _summary([], measures=["compute"])
    assert ("retention", "acme") in reads.calls
    assert [c for c in reads.calls if c[0] == "compute"] == []
    assert reads.counted_from == "no statement"


# One statement's response summary, as `ch.query_all` folds it into the request's bag.
_STATEMENT = {"read_rows": "1000", "read_bytes": "64000", "elapsed_ns": "2000000"}


@pytest.mark.parametrize("org_admin", [False, True], ids=["viewer", "org-admin"])
def test_a_summary_that_reads_compute_holds_its_store_parts_back_over_http(
    monkeypatch: pytest.MonkeyPatch, org_admin: bool
) -> None:
    """The compute statement reads every org's statements in the query log, and for a
    caller who is not an org admin the org's ledger in every namespace too: what it read
    would tell how much other orgs ran, or how many statements a held call ran. So a
    summary that reads compute, an org admin's too, answers no `ch` part in
    `Server-Timing`, and its ledger row keeps no statement figure and says it held its
    store parts back. The same summary without compute answers the part and keeps the
    figures. A summary that reports its compute statement's reads, for any caller, fails
    the second request."""
    rows: list[Any] = []
    op = OPERATIONS_BY_NAME["cost.summary"]
    wired = wire(monkeypatch, [op], rows)
    reads = _Reads(monkeypatch, [_row(namespace="n")])
    monkeypatch.setattr(h, "_org_admin", lambda org: org_admin)
    summary_rows, compute = reads.summary_rows, reads.compute

    async def summary_read(*a: Any, **kw: Any) -> Any:
        request_work.note_ch_summary(dict(_STATEMENT))
        return await summary_rows(*a, **kw)

    async def compute_read(*a: Any, **kw: Any) -> Any:
        request_work.note_ch_summary(dict(_STATEMENT))
        return await compute(*a, **kw)

    monkeypatch.setattr(cost_store, "summary_rows", summary_read)
    monkeypatch.setattr(usage_measures, "compute_rows", compute_read)
    body = {
        "org": "o",
        "namespace": "n",
        "from_date": str(FROM),
        "to_date": str(TO),
        "group_by": [],
    }
    plain = wired.post(op, body)
    assert plain.status_code == 200, plain.text
    assert "ch;" in plain.headers["Server-Timing"]
    measured = wired.post(op, {**body, "measures": ["compute"]})
    assert measured.status_code == 200, measured.text
    assert measured.json()["total_compute_cpu_s"] == 6.0
    assert "ch;" not in measured.headers["Server-Timing"]
    plain_row, measured_row = [r for r in rows if r.operation == "cost.summary"]
    assert plain_row.args["out_ch_statements"] == "1"
    assert STORE_PARTS_WITHHELD not in plain_row.args
    # The share's wait and peak stay on a held row: they do not grow with the statements.
    figures = {
        k: v
        for k, v in measured_row.args.items()
        if k.startswith(("out_ch_", "out_pg_")) and not k.startswith("out_ch_share_")
    }
    assert (figures, measured_row.args[STORE_PARTS_WITHHELD]) == ({}, "true")
