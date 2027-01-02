"""cost.summary leaves out the decision mining worker's rows of a per-item source, whose
copies each item's list lets some readers read, for a caller who does not read a mirror's
spend: its rows and its totals alike, grouped by source, by day or by operation. So does a
row booked to an id the registry does not hold as the namespace's source, or to none. An
org admin of the org reads them, and complete namespace-day totals count them, as they
count marked spend, though not in their compute. A summary that may leave rows out sends
the same statements and answers the same fields whether or not it does, and holds its
store figures back either way. The statements run on clickhouse-local against the
production table definitions."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth.context import OrgScopeFilter
from server.core import request_work
from server.core.errors import BackendUnavailableError
from server.insights.api.models_cost import CostSummaryInput, CostSummaryOutput
from server.insights.app import cost as h
from server.insights.store import cost as cost_store
from server.insights.store import usage_measures
from server.knowledge.app import source_names
from server.knowledge.domain import mining
from server.knowledge.domain.sources import MIRRORED_ACCESS, OBSERVED_ACCESS, KnowledgeSource
from server.memory.domain.decision_rederive import OPERATION as REDERIVE
from tests.fixtures.ledger_rows import event_row, insert_sql
from tests.unit import schema_ddl
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

NOW = datetime.now(UTC)
TODAY = NOW.date()
MINING = mining.LEDGER_OPERATION
ITEM_WORK = mining.ITEM_WORK_OPERATIONS
PER_ITEM = "5f0c1d2e-0000-4000-8000-0000000000a1"
SHARED = "5f0c1d2e-0000-4000-8000-0000000000a2"
# An id the registry does not hold: a newer source took the name of the one it named.
GONE = "5f0c1d2e-0000-4000-8000-0000000000a3"
# team-b's source, which the registry does not hold either.
GONE_B = "5f0c1d2e-0000-4000-8000-0000000000b1"
# team-docs' sources, whose documents a decision of team-a may cite: a shared one and a
# per-item one.
DOCS_SHARED = "5f0c1d2e-0000-4000-8000-0000000000d1"
DOCS_PER_ITEM = "5f0c1d2e-0000-4000-8000-0000000000d2"
UPLOADS = mining.uploads_source_id("acme", "team-a")

sql_test = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _mined(source_id: str | None, cost: float, namespace: str = "team-a") -> dict[str, Any]:
    return event_row(
        ts=NOW,
        namespace=namespace,
        agent="-",
        operation=MINING,
        kind="worker",
        request_id="",
        args={} if source_id is None else {"source_id": source_id},
        upstream_cost_usd=cost,
    )


# team-a's rows: a search call, and one mining run for each of a per-item source, a source
# shown to every reader, the namespace's uploads, an id the registry no longer holds and
# no source at all. team-b's: a search call and a run for a source the registry does not
# hold.
LEDGER = (
    event_row(ts=NOW, operation="memory.search", upstream_cost_usd=1.0),
    _mined(PER_ITEM, 0.5),
    _mined(SHARED, 0.25),
    _mined(UPLOADS, 0.125),
    _mined(GONE, 0.0625),
    _mined(None, 0.03125),
    event_row(ts=NOW, namespace="team-b", operation="memory.search", upstream_cost_usd=2.0),
    _mined(GONE_B, 0.015625, namespace="team-b"),
)
# The same ledger less the rows a viewer's summary leaves out.
SHOWN = tuple(LEDGER[i] for i in (0, 2, 3, 6))


class _Recording(LocalCH):
    """clickhouse-local over `rows`, the roll-up folding none of them (`_summary`), so a
    summary it answers reads them from the events; the statements sent are kept."""

    def __init__(self, rows: Sequence[dict[str, Any]], *more: str) -> None:
        super().__init__(
            ddl("agent_events"),
            ddl("agent_events_private"),
            ddl("agent_cost_rollup_daily"),
            *(insert_sql("loom.agent_events", [r]) for r in rows),
            *more,
        )
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append(sql)
        return await super().query_all(sql, params, **kw)


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> list[list[str]]:
    """The registry: the per-item source (mirrored unless the test asks for observed) and
    the shared one, both in team-a, and a per-item and a shared one in team-docs; each
    source named by its id. Each read of namespaces keeps the namespaces it asked for."""
    access = getattr(request, "param", MIRRORED_ACCESS)
    asked: list[list[str]] = []
    held = [
        KnowledgeSource("acme", "team-a", "tickets", "linear", PER_ITEM, access=access),
        KnowledgeSource("acme", "team-a", "wiki", "notion", SHARED),
        KnowledgeSource("acme", "team-docs", "cases", "linear", DOCS_PER_ITEM, access=access),
        KnowledgeSource("acme", "team-docs", "handbook", "notion", DOCS_SHARED),
    ]

    async def registered_in(org: str, namespaces: Sequence[str], **_: Any) -> list[Any]:
        asked.append(list(namespaces))
        return [src for src in held if src.namespace in namespaces]

    async def judged_by_id(org: str, ids: Sequence[str], **_: Any) -> list[Any]:
        return [src for src in held if src.source_id in ids]

    async def names_of(
        org: str, ids: list[str], *, namespace: str | None, scope: OrgScopeFilter | None
    ) -> dict[str, str]:
        return {i: i for i in ids}

    monkeypatch.setattr(source_names.store, "registered_in", registered_in)
    monkeypatch.setattr(source_names.store, "judged_by_id", judged_by_id)
    monkeypatch.setattr(source_names, "names_of", names_of)
    return asked


def _summary(
    monkeypatch: pytest.MonkeyPatch,
    group_by: list[str],
    *,
    operation: str | None = None,
    org_admin: bool = False,
    namespace: str | None = "team-a",
    measures: Sequence[str] = (),
    ch: LocalCH | None = None,
    folded: bool = False,
) -> tuple[CostSummaryOutput, bool]:
    """The summary, and whether it held its store figures back. Unless `folded`, the
    roll-up holds no mark, so the summary reads every row from the events."""

    async def nothing_folded(ch: Any) -> tuple[date, dict[date, Any]]:
        return TODAY.replace(day=1), {}

    client = ch or _Recording(LEDGER)
    monkeypatch.setattr(h, "get_client", lambda: client)
    monkeypatch.setattr(h, "_org_admin", lambda org: org_admin)
    if not folded:
        monkeypatch.setattr(cost_store, "rollup_marks", nothing_folded)
    inp = CostSummaryInput(
        org="acme",
        namespace=namespace,
        from_date=TODAY,
        to_date=TODAY,
        group_by=group_by,
        operation=operation,
        measures=list(measures),
    )

    async def run() -> tuple[CostSummaryOutput, bool]:
        request_work.begin()
        out = await h.handle_cost_summary(inp)
        return out, request_work.store_parts_withheld()

    return asyncio.run(run())


@sql_test
@pytest.mark.parametrize("registry", [MIRRORED_ACCESS, OBSERVED_ACCESS], indirect=True)
def test_by_source_a_viewer_reads_no_per_item_source_s_mining(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    out, held = _summary(monkeypatch, ["source", "day"], operation=MINING)
    # The per-item source, the id the registry does not hold and the row of no source are
    # left out.
    assert {r.source: r.cost_usd for r in out.rows} == {SHARED: 0.25, UPLOADS: 0.125}
    assert (out.total_ops, out.total_cost_usd) == (2, 0.375)
    assert held
    # One read of the summary's namespace's registry, whatever the ledger holds.
    assert registry == [["team-a"]]


@sql_test
@pytest.mark.parametrize(
    ("group_by", "rows"),
    [
        (["operation"], {"memory.search": 1.0, MINING: 0.375}),
        (["model"], {"": 1.375}),
        (["namespace", "agent"], {("team-a", "agent-a"): 1.0, ("team-a", "-"): 0.375}),
        # Every row names no session: the undeclared group.
        (["session_id"], {"": 1.375}),
    ],
    ids=["by_operation", "by_model", "by_namespace_and_agent", "by_session"],
)
def test_a_viewer_s_other_summaries_leave_the_rows_out_of_rows_and_totals(
    monkeypatch: pytest.MonkeyPatch,
    registry: list[list[str]],
    group_by: list[str],
    rows: dict[Any, float],
) -> None:
    out, held = _summary(monkeypatch, group_by)
    got = {
        (r.namespace, r.agent) if len(group_by) == 2 else getattr(r, group_by[0]): r.cost_usd
        for r in out.rows
    }
    assert got == rows
    assert (out.total_ops, out.total_cost_usd) == (3, 1.375)
    assert held


@sql_test
@pytest.mark.parametrize(
    "group_by",
    [["day", "agent", "operation"], ["source", "day"]],
    ids=["from_the_rollup", "by_source"],
)
def test_a_summary_answers_alike_whether_or_not_it_leaves_rows_out(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]], group_by: list[str]
) -> None:
    """A ledger that holds rows the summary leaves out, and one that holds only the rows it
    shows: the same statements, the same fields and the same rows, the store figures held
    back in both. The roll-up's summary answers no response tokens and no cache figures in
    both, as it does for any caller."""
    answers = []
    for rows in (LEDGER, SHOWN):
        ch = _Recording(rows)
        out, held = _summary(monkeypatch, group_by, ch=ch)
        # Rows of as many ops come in no set order.
        out.rows.sort(key=lambda r: r.model_dump_json())
        answers.append((out, held, ch.sent))
    (left_out, held_out, sent_out), (none_out, held_none, sent_none) = answers
    assert left_out == none_out
    assert held_out and held_none
    assert sent_out == sent_none
    if "source" not in group_by:
        assert {r.response_tokens for r in left_out.rows} == {None}
        assert {r.cache_read_tokens for r in left_out.rows} == {0}


# Rows a refresh folded took their ingest this long before the refresh, which then folds to
# an hour past it in every run: each statement runs the refresh again, and the marks a
# summary reads first must be those its statement reads.
FOLDED_AT = NOW - timedelta(hours=2)


def _fold() -> str:
    """One refresh of the roll-up: its view's statement, appended to the target."""
    head, body = schema_ddl.ddl("agent_cost_rollup_refresh").split("SQL SECURITY DEFINER\nAS ", 1)
    listed = ", ".join(re.findall(r"^    `(\w+)`", head, re.M))
    return f"INSERT INTO loom.agent_cost_rollup_daily ({listed}) {body.rstrip(';')}"


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


class _Folded(_Recording):
    """`_Recording` that answers the roll-up's marks, and the sentinels its statement
    reads, as the driver types them: a date and UTC datetimes."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        for r in rows:
            if "mark_month" in r:
                r["mark_month"] = date.fromisoformat(r["mark_month"])
                r["mark"], r["mark_since"] = _at(r["mark"]), _at(r["mark_since"])
        return rows

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        row = await super().query_one(sql, params, **kw)
        if sql == cost_store._MARKS_SQL:
            row["this_month"] = date.fromisoformat(row["this_month"])
            row["marks"] = [(date.fromisoformat(d), _at(m), _at(t)) for d, m, t in row["marks"]]
        return row


def _folded_ledger() -> _Recording:
    """The roll-up folded a search call, a per-item source's run booked before the worker
    marked such runs, a shared source's run and a marked run of the per-item source; past
    its mark come another run of each source, the per-item one marked."""

    def stored(table: str, row: dict[str, Any], **more: Any) -> str:
        return insert_sql(f"loom.{table}", [{**row, **more}])

    def marked(cost: float) -> dict[str, Any]:
        return {**_mined(PER_ITEM, cost), "mirror_marked": 1}

    return _Folded(
        (),
        stored("agent_events", LEDGER[0], ingested_at=FOLDED_AT),
        stored("agent_events", _mined(PER_ITEM, 0.5), ingested_at=FOLDED_AT),
        stored("agent_events", _mined(SHARED, 0.25), ingested_at=FOLDED_AT),
        stored("agent_events_private", marked(0.03125), ingested_at=FOLDED_AT),
        _fold(),
        stored("agent_events", _mined(SHARED, 0.125)),
        stored("agent_events_private", marked(0.015625)),
    )


@sql_test
@pytest.mark.parametrize("org_admin", [False, True], ids=["viewer", "org_admin"])
def test_mining_rows_the_rollup_folded_count_once_and_marked_runs_as_marked_spend(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]], org_admin: bool
) -> None:
    """A viewer's summary reads every mining row from the events and none from the roll-up,
    so a folded shared run counts once, and counts no run of the per-item source, marked or
    not; an org admin's reads the roll-up and the rows past its mark, the marked runs as
    marked spend, each row once. Complete totals count every row."""
    ch = _folded_ledger()
    # The roll-up folded the rows ingested before its mark, the marked run as marked spend.
    folded = asyncio.run(
        ch.query_all(
            "SELECT operation, countMerge(ops_state) AS ops, countMerge(marked_ops_state) AS "
            "marked FROM loom.agent_cost_rollup_daily WHERE org = 'acme' GROUP BY operation"
        )
    )
    assert {r["operation"]: (int(r["ops"]), int(r["marked"])) for r in folded} == {
        "memory.search": (1, 0),
        MINING: (2, 1),
    }
    out, held = _summary(monkeypatch, ["operation"], org_admin=org_admin, ch=ch, folded=True)
    if org_admin:
        mined = 0.5 + 0.25 + 0.03125 + 0.125 + 0.015625
        assert {r.operation: (r.ops, r.cost_usd) for r in out.rows} == {
            "memory.search": (1, 1.0),
            MINING: (5, mined),
        }
    else:
        assert {r.operation: (r.ops, r.cost_usd) for r in out.rows} == {
            "memory.search": (1, 1.0),
            MINING: (2, 0.375),
        }
    # Every summary holds its store figures back: each read tests its rows for labels.
    assert held
    totals, held = _summary(monkeypatch, ["namespace", "day"], ch=_folded_ledger(), folded=True)
    assert [(r.ops, r.cost_usd) for r in totals.rows] == [(6, 1.921875)]
    assert held


@sql_test
@pytest.mark.parametrize("org_admin", [False, True], ids=["viewer", "org_admin"])
def test_by_group_a_viewer_reads_no_per_item_source_s_mining(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]], org_admin: bool
) -> None:
    """The scan that joins the groups leaves the rows out as the roll-up's reads do."""
    ledger = (
        event_row(
            ts=NOW, subject="alice@example.com", operation="memory.search", upstream_cost_usd=1.0
        ),
        *LEDGER[1:],
    )
    group = {
        "org": "acme",
        "group_id": "eng",
        "members": ["alice@example.com"],
        "deleted": False,
        "version": 1,
    }
    ch = _Recording(ledger, ddl("principal_groups"), insert_sql("loom.principal_groups", [group]))
    out, held = _summary(monkeypatch, ["idp_group"], org_admin=org_admin, ch=ch)
    mined = 0.96875 if org_admin else 0.375
    assert {r.idp_group: r.cost_usd for r in out.rows} == {"group:eng": 1.0, "": mined}
    assert out.total_cost_usd == 1.0 + mined
    assert held  # as every summary: its reads test each row for labels


@sql_test
def test_an_org_admin_reads_every_source_s_mining(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    out, held = _summary(monkeypatch, ["source", "day"], operation=MINING, org_admin=True)
    assert {r.source: r.cost_usd for r in out.rows} == {
        PER_ITEM: 0.5,
        SHARED: 0.25,
        UPLOADS: 0.125,
        GONE: 0.0625,
        "": 0.03125,
    }
    assert held  # as every summary: its reads test each row for labels
    assert registry == []


@sql_test
def test_an_org_wide_viewer_summary_leaves_each_namespace_s_rows_out(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    """The registry is read for the namespaces the caller's org scope lists."""

    async def member_of(org: str, **_: Any) -> OrgScopeFilter:
        return OrgScopeFilter(
            accessible=True,
            where=" AND namespace IN {ns_list:Array(String)}",
            params={"ns_list": ["team-a", "team-b"]},
            names=("team-a", "team-b"),
        )

    monkeypatch.setattr(auth_context, "resolve_org_scope", member_of)
    out, held = _summary(monkeypatch, ["namespace", "operation"], namespace=None)
    assert {(r.namespace, r.operation): r.cost_usd for r in out.rows} == {
        ("team-a", "memory.search"): 1.0,
        ("team-a", MINING): 0.375,
        ("team-b", "memory.search"): 2.0,
    }
    assert held
    assert registry == [["team-a", "team-b"]]


async def _whole_org(org: str, **_: Any) -> OrgScopeFilter:
    """A scope that admits the org and lists no namespace."""
    return OrgScopeFilter(accessible=True, where="", params={}, names=None)


@sql_test
def test_an_org_wide_summary_whose_scope_lists_no_namespace_reads_the_worked_ones(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    """Fails when an org-wide summary whose scope lists no namespace reads no registry, or
    reads a row's source to find which: it reads which namespaces hold the operations' rows,
    then their registry."""
    monkeypatch.setattr(auth_context, "resolve_org_scope", _whole_org)
    ch = _Recording(LEDGER)
    out, held = _summary(monkeypatch, ["namespace", "operation"], namespace=None, ch=ch)
    assert {(r.namespace, r.operation): r.cost_usd for r in out.rows} == {
        ("team-a", "memory.search"): 1.0,
        ("team-a", MINING): 0.375,
        ("team-b", "memory.search"): 2.0,
    }
    assert held
    assert sorted(registry[0]) == ["team-a", "team-b"]
    (probe,) = [sql for sql in ch.sent if "SELECT DISTINCT namespace" in sql]
    # The events' union lists `args`; the probe reads no key of it.
    assert "args[" not in probe


@sql_test
def test_past_the_namespaces_read_every_row_of_the_operations_is_left_out(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    monkeypatch.setattr(auth_context, "resolve_org_scope", _whole_org)
    monkeypatch.setattr(cost_store, "WORKED_NAMESPACES_MAX", 1)
    out, held = _summary(monkeypatch, ["operation"], namespace=None)
    assert {r.operation: r.cost_usd for r in out.rows} == {"memory.search": 3.0}
    assert held
    # The registry statement is sent all the same, for no namespace.
    assert registry == [[]]


@sql_test
def test_an_unread_registry_fails_the_summary(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    async def unread(org: str, namespaces: Sequence[str], **_: Any) -> list[KnowledgeSource]:
        raise BackendUnavailableError("registry down")

    monkeypatch.setattr(source_names.store, "registered_in", unread)
    with pytest.raises(BackendUnavailableError):
        _summary(monkeypatch, ["source", "day"], operation=MINING)


@sql_test
@pytest.mark.parametrize("worked", ["none", "past_the_bound"])
def test_an_unread_registry_fails_an_org_wide_summary_whatever_its_window_holds(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]], worked: str
) -> None:
    """Fails when an org-wide summary whose scope lists no namespace answers while the
    registry cannot be read because its window holds no row of the operations, or holds
    them in more namespaces than it reads: whether it fails would tell whether a source's
    items were worked on."""

    async def unread(org: str, namespaces: Sequence[str], **_: Any) -> list[KnowledgeSource]:
        raise BackendUnavailableError("registry down")

    monkeypatch.setattr(auth_context, "resolve_org_scope", _whole_org)
    monkeypatch.setattr(source_names.store, "registered_in", unread)
    rows = LEDGER
    if worked == "none":
        rows = tuple(r for r in LEDGER if r["operation"] == "memory.search")
    else:
        monkeypatch.setattr(cost_store, "WORKED_NAMESPACES_MAX", 1)
    with pytest.raises(BackendUnavailableError):
        _summary(monkeypatch, ["operation"], namespace=None, ch=_Recording(rows))


@sql_test
def test_complete_namespace_day_totals_count_every_row_and_read_no_sources(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    """Totals by namespace and day count every row, as the budget does; a summary of
    another operation holds no mining row: neither asks the registry. Each holds its store
    figures back, as every summary does, since its reads test each row for labels."""
    out, held = _summary(monkeypatch, ["namespace", "day"])
    assert [(r.namespace, r.day, r.cost_usd) for r in out.rows] == [("team-a", TODAY, 1.96875)]
    assert held
    # One namespace's one day by day is the same total.
    assert _summary(monkeypatch, ["day"])[0].total_cost_usd == 1.96875
    out, held = _summary(monkeypatch, ["day"], operation="memory.search")
    assert (out.total_cost_usd, held) == (1.0, True)
    assert registry == []


@pytest.mark.parametrize("org_admin", [False, True], ids=["viewer", "org_admin"])
def test_complete_totals_leave_the_rows_out_of_their_compute_alone(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]], org_admin: bool
) -> None:
    """A viewer's complete totals count the rows' spend and not their compute, as for a
    marked call; an org admin's count both."""
    computed: list[tuple[str, dict[str, Any]]] = []

    async def spend() -> list[dict[str, Any]]:
        counts = dict.fromkeys(("errors", "tokens", "embed_tokens", "unpriced_ops"), 0)
        return [
            {"namespace": "team-a", "day": TODAY, "ops": 6, "cost_usd": 1.96875, "lat_q": []}
            | counts
        ]

    async def compute_rows(
        where: str, params: dict[str, Any], **_: Any
    ) -> tuple[list[dict[str, Any]], float]:
        computed.append((where, params))
        return [], 0.0

    async def logged(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(h, "_summary_reads", _reads(spend))
    monkeypatch.setattr(usage_measures, "compute_rows", compute_rows)
    monkeypatch.setattr(usage_measures, "compute_from", logged)
    out, held = _summary(
        monkeypatch, ["namespace", "day"], measures=["compute"], org_admin=org_admin
    )
    assert out.total_cost_usd == 1.96875
    # Compute holds the figures back for every caller.
    assert held
    ((where, params),) = computed
    if org_admin:
        assert "kept_src" not in params
        assert registry == []
    else:
        cut = cost_store.source_cut(ITEM_WORK, [], rederive_op=REDERIVE, rederived=[])
        assert where.endswith(cut.term)
        assert (params["cut_ops"], params["kept_src"], params["kept_rederived"]) == (
            list(ITEM_WORK),
            sorted([("team-a", SHARED), ("team-a", UPLOADS)]),
            [],
        )
        assert registry == [["team-a"]]


def _reads(rows: Any) -> Any:
    """A `_summary_reads` that answers `rows()` and no cache totals, for complete totals:
    its reads leave no row out."""

    async def reads(
        *_a: Any, cut: cost_store.SourceCut | None, **_k: Any
    ) -> tuple[list[dict[str, Any]], None, int, float]:
        assert cut is None
        return await rows(), None, 0, 0.0

    return reads
