"""cost.summary leaves out the decision mining worker's rows of a per-item source, whose
copies each item's list lets some readers read, for a caller who does not read a mirror's
spend: its rows and its totals alike, grouped by source, by day or by operation. So does a
row booked to an id the registry does not hold as the namespace's source. An org admin of
the org reads them, and complete namespace-day totals count them, as they count marked
spend. The statements run on clickhouse-local against the production table definitions."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any

import pytest

from server.auth.context import OrgScopeFilter
from server.core.errors import BackendUnavailableError
from server.insights.api.models_cost import CostSummaryInput, CostSummaryOutput
from server.insights.app import cost as h
from server.insights.store import cost as cost_store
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
UPLOADS = mining.uploads_source_id("acme", "team-a")

sql_test = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _mined(source_id: str, cost: float) -> dict[str, Any]:
    return event_row(
        ts=NOW,
        agent="-",
        operation=MINING,
        kind="worker",
        request_id="",
        args={"source_id": source_id},
        upstream_cost_usd=cost,
    )


def _ch() -> LocalCH:
    """A search call, and one mining run for each of a per-item source, a source shown to
    every reader, the namespace's uploads and an id the registry no longer holds. The
    roll-up has folded none of them (`_summary`), so a summary it answers reads them from
    the events."""
    rows = [
        event_row(ts=NOW, operation="memory.search", upstream_cost_usd=1.0),
        _mined(PER_ITEM, 0.5),
        _mined(SHARED, 0.25),
        _mined(UPLOADS, 0.125),
        _mined(GONE, 0.0625),
    ]
    return LocalCH(
        ddl("agent_events"),
        ddl("agent_events_private"),
        ddl("agent_cost_rollup_daily"),
        *(insert_sql("loom.agent_events", [r]) for r in rows),
    )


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
) -> CostSummaryOutput:
    async def nothing_folded(ch: Any) -> tuple[date, dict[date, Any]]:
        return TODAY.replace(day=1), {}

    monkeypatch.setattr(h, "get_client", _ch)
    monkeypatch.setattr(h, "_org_admin", lambda org: org_admin)
    monkeypatch.setattr(cost_store, "rollup_marks", nothing_folded)
    inp = CostSummaryInput(
        org="acme",
        namespace="team-a",
        from_date=TODAY,
        to_date=TODAY,
        group_by=group_by,
        operation=operation,
    )
    return asyncio.run(h.handle_cost_summary(inp))


@sql_test
@pytest.mark.parametrize("registry", [MIRRORED_ACCESS, OBSERVED_ACCESS], indirect=True)
def test_by_source_a_viewer_reads_no_per_item_source_s_mining(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    out = _summary(monkeypatch, ["source", "day"], operation=MINING)
    assert {r.source: r.cost_usd for r in out.rows} == {SHARED: 0.25, UPLOADS: 0.125}
    assert (out.total_ops, out.total_cost_usd) == (2, 0.375)
    # The uploads id is no registered source's, so the registry is not asked for it.
    assert registry == [sorted([PER_ITEM, SHARED, GONE])]


@sql_test
@pytest.mark.parametrize(
    ("group_by", "rows"),
    [
        (["operation"], {"memory.search": 1.0, MINING: 0.375}),
        (["model"], {"": 1.375}),
        (["namespace", "agent"], {("team-a", "agent-a"): 1.0, ("team-a", "-"): 0.375}),
    ],
    ids=["by_operation", "by_model", "by_namespace_and_agent"],
)
def test_a_viewer_s_other_summaries_leave_the_rows_out_of_rows_and_totals(
    monkeypatch: pytest.MonkeyPatch,
    registry: list[list[str]],
    group_by: list[str],
    rows: dict[Any, float],
) -> None:
    out = _summary(monkeypatch, group_by)
    got = {
        (r.namespace, r.agent) if len(group_by) == 2 else getattr(r, group_by[0]): r.cost_usd
        for r in out.rows
    }
    assert got == rows
    assert out.total_cost_usd == 1.375


@sql_test
def test_an_org_admin_reads_every_source_s_mining(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    out = _summary(monkeypatch, ["source", "day"], operation=MINING, org_admin=True)
    assert {r.source: r.cost_usd for r in out.rows} == {
        PER_ITEM: 0.5,
        SHARED: 0.25,
        UPLOADS: 0.125,
        GONE: 0.0625,
    }
    assert registry == []


@sql_test
def test_past_the_sources_read_every_mining_row_is_left_out(
    monkeypatch: pytest.MonkeyPatch, registry: list[list[str]]
) -> None:
    monkeypatch.setattr(cost_store, "BOOKED_SOURCES_MAX", 3)
    out = _summary(monkeypatch, ["operation"])
    assert {r.operation: r.cost_usd for r in out.rows} == {"memory.search": 1.0}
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
    another operation holds no mining row: neither asks the registry."""
    out = _summary(monkeypatch, ["namespace", "day"])
    assert [(r.namespace, r.day, r.cost_usd) for r in out.rows] == [("team-a", TODAY, 1.9375)]
    # One namespace's one day by day is the same total.
    assert _summary(monkeypatch, ["day"]).total_cost_usd == 1.9375
    out = _summary(monkeypatch, ["day"], operation="memory.search")
    assert out.total_cost_usd == 1.0
    assert registry == []
