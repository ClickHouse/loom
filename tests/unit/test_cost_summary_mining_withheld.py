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
from collections.abc import Sequence
from datetime import UTC, date, datetime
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
from tests.fixtures.ledger_rows import event_row, insert_sql
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

NOW = datetime.now(UTC)
TODAY = NOW.date()
MINING = mining.LEDGER_OPERATION
PER_ITEM = "5f0c1d2e-0000-4000-8000-0000000000a1"
SHARED = "5f0c1d2e-0000-4000-8000-0000000000a2"
# An id the registry does not hold: a newer source took the name of the one it named.
GONE = "5f0c1d2e-0000-4000-8000-0000000000a3"
# team-b's source, which the registry does not hold either.
GONE_B = "5f0c1d2e-0000-4000-8000-0000000000b1"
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

    def __init__(self, rows: Sequence[dict[str, Any]]) -> None:
        super().__init__(
            ddl("agent_events"),
            ddl("agent_events_private"),
            ddl("agent_cost_rollup_daily"),
            *(insert_sql("loom.agent_events", [r]) for r in rows),
        )
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append(sql)
        return await super().query_all(sql, params, **kw)


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> list[list[str]]:
    """The registry: the per-item source (mirrored unless the test asks for observed) and
    the shared one, both in team-a; each source named by its id."""
    access = getattr(request, "param", MIRRORED_ACCESS)
    asked: list[list[str]] = []

    async def latest_by_id(org: str, ids: list[str], **_: Any) -> list[KnowledgeSource]:
        asked.append(list(ids))
        held = [
            KnowledgeSource("acme", "team-a", "tickets", "linear", PER_ITEM, access=access),
            KnowledgeSource("acme", "team-a", "wiki", "notion", SHARED),
        ]
        return [src for src in held if src.source_id in ids]

    async def names_of(
        org: str, ids: list[str], *, namespace: str | None, scope: OrgScopeFilter | None
    ) -> dict[str, str]:
        return {i: i for i in ids}

    monkeypatch.setattr(source_names.store, "latest_by_id", latest_by_id)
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
) -> tuple[CostSummaryOutput, bool]:
    """The summary, and whether it held its store figures back."""

    async def nothing_folded(ch: Any) -> tuple[date, dict[date, Any]]:
        return TODAY.replace(day=1), {}

    client = ch or _Recording(LEDGER)
    monkeypatch.setattr(h, "get_client", lambda: client)
    monkeypatch.setattr(h, "_org_admin", lambda org: org_admin)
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
    # The uploads id is no registered source's, so the registry is not asked for it.
    assert registry == [sorted([PER_ITEM, SHARED, GONE])]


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
    assert not held
    assert registry == []


@sql_test
def test_an_org_wide_viewer_summary_leaves_each_namespace_s_rows_out(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    """The probe reads the rows of every namespace the caller's org scope admits."""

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
    assert registry == [sorted([PER_ITEM, SHARED, GONE, GONE_B])]


@sql_test
def test_past_the_sources_read_every_mining_row_is_left_out(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    monkeypatch.setattr(cost_store, "BOOKED_SOURCES_MAX", 3)
    out, held = _summary(monkeypatch, ["operation"])
    assert {r.operation: r.cost_usd for r in out.rows} == {"memory.search": 1.0}
    assert held
    assert registry == []


@sql_test
def test_an_unread_registry_fails_the_summary(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    async def unread(org: str, ids: list[str], **_: Any) -> list[KnowledgeSource]:
        raise BackendUnavailableError("registry down")

    monkeypatch.setattr(source_names.store, "latest_by_id", unread)
    with pytest.raises(BackendUnavailableError):
        _summary(monkeypatch, ["source", "day"], operation=MINING)


@sql_test
def test_complete_namespace_day_totals_count_every_row_and_read_no_sources(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    """Totals by namespace and day count every row, as the budget does; a summary of
    another operation holds no mining row: neither asks the registry or holds its store
    figures back."""
    out, held = _summary(monkeypatch, ["namespace", "day"])
    assert [(r.namespace, r.day, r.cost_usd) for r in out.rows] == [("team-a", TODAY, 1.96875)]
    assert not held
    # One namespace's one day by day is the same total.
    assert _summary(monkeypatch, ["day"])[0].total_cost_usd == 1.96875
    out, held = _summary(monkeypatch, ["day"], operation="memory.search")
    assert (out.total_cost_usd, held) == (1.0, False)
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

    async def booked(*_a: Any, **_k: Any) -> list[tuple[str, str]]:
        return [("team-a", PER_ITEM), ("team-a", SHARED), ("team-a", "")]

    async def logged(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(h, "_summary_reads", _reads(spend))
    monkeypatch.setattr(cost_store, "sources_booked", booked)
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
        assert "withheld_src" not in params
        assert registry == []
    else:
        assert where.endswith(cost_store.mining_cut(MINING, []).term)
        assert (params["mined_op"], params["withheld_src"]) == (MINING, sorted([PER_ITEM, ""]))
        assert registry == [[PER_ITEM, SHARED]]


def _reads(rows: Any) -> Any:
    """A `_summary_reads` that answers `rows()` and no cache totals."""

    async def reads(*_a: Any, **_k: Any) -> tuple[list[dict[str, Any]], None, int, float]:
        return await rows(), None, 0, 0.0

    return reads
