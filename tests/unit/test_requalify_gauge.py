"""The state behind `LoomSourceRequalifyFailed`: the catalogue leg's `contract` row of each
source assigned to a worker subject, written when its `requalify` changes and daily while
it is set, and the census gauge `loom.source.requalify_sources` that counts the sources
whose newest row has it set."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import catalog_leg, catalog_stats, conformance
from server.knowledge.domain.sources import KnowledgeSource
from server.observability import metrics_gauges, otel_probes
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.test_code_state_gauges import _Meter
from tests.unit.test_source_conformance import DIGEST, OTHER, _assigned

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
OWED = {"digest": DIGEST, "words": ["listing"], "at": NOW.isoformat(), "reason": "nightly"}
SET = json.dumps({"requalify": OWED}, sort_keys=True)


def test_a_contract_body_holds_the_current_specs_requalify_alone() -> None:
    src = _assigned()
    assert catalog_stats.contract_body(src, {}) == catalog_stats.NO_REQUALIFY
    assert catalog_stats.contract_body(src, {conformance.REQUALIFY_KEY: OWED}) == SET
    stale = {**OWED, "digest": OTHER}
    assert catalog_stats.contract_body(src, {conformance.REQUALIFY_KEY: stale}) == (
        catalog_stats.NO_REQUALIFY
    )


@pytest.mark.parametrize(
    ("newest", "body", "due"),
    [
        (None, catalog_stats.NO_REQUALIFY, False),  # nothing owed and nothing written
        (None, SET, True),
        ((NOW - timedelta(hours=1), SET), SET, False),
        ((NOW - timedelta(days=1), SET), SET, True),  # rewritten before the TTL takes it
        ((NOW - timedelta(days=3), catalog_stats.NO_REQUALIFY), catalog_stats.NO_REQUALIFY, False),
        ((NOW - timedelta(minutes=1), SET), catalog_stats.NO_REQUALIFY, True),  # cleared
    ],
)
def test_a_contract_row_is_written_on_a_change_and_daily_while_set(
    newest: Any, body: str, due: bool
) -> None:
    assert catalog_stats.contract_due(newest, body, NOW) is due


class _Budget:
    """A pass budget spent after `reads` namespaces' states are read."""

    def __init__(self, reads: int) -> None:
        self.left = reads

    def exhausted(self) -> bool:
        self.left -= 1
        return self.left < 0


@pytest.fixture
def cursor(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The governance pass's cursor: what the last pass left, then what this one leaves."""
    held: dict[str, Any] = {}

    def left(key: str, value: Any) -> None:
        held[key] = value

    monkeypatch.setattr(catalog_stats.pass_context, "resume_key", held.get)
    monkeypatch.setattr(catalog_stats.pass_context, "set_cursor_key", left)
    return held


def test_one_insert_writes_the_due_rows_of_the_worker_sources(
    monkeypatch: pytest.MonkeyPatch, cursor: dict[str, Any]
) -> None:
    """Fails when a source no worker subject is assigned gets a row, when a source whose
    row is current is written again, or when a row lands outside the source's own
    namespace."""
    owed = _assigned()
    quiet = dataclasses.replace(owed, name="quiet", source_id="s-quiet")
    native = KnowledgeSource(
        org="acme", namespace="team", name="drive", kind="gdrive", source_id="s-drive"
    )
    states = {
        owed.name: {"detail": json.dumps({conformance.REQUALIFY_KEY: OWED})},
        "quiet": {"detail": "{}"},
    }
    asked: list[Any] = []
    written: list[list[Any]] = []

    async def read_states(org: str, namespace: str, names: dict[str, str]) -> dict[str, Any]:
        asked.append((org, namespace, sorted(names)))
        return states

    async def newest_contracts(orgs: list[str], **_: Any) -> dict[Any, Any]:
        return {}

    async def write_stats(rows: list[Any], **_: Any) -> None:
        written.append(list(rows))

    monkeypatch.setattr(catalog_stats.source_store, "read_states", read_states)
    monkeypatch.setattr(catalog_stats.catalog_store, "newest_contracts", newest_contracts)
    monkeypatch.setattr(catalog_stats.catalog_store, "write_stats", write_stats)
    srcs = [owed, quiet, native]
    assert asyncio.run(catalog_stats.write_contracts(srcs, budget=_Budget(1))) is True  # type: ignore[arg-type]
    assert asked == [("acme", "team", sorted([owed.name, "quiet"]))]
    [[row]] = written
    assert (row["kind"], row["namespace"], row["home_namespace"]) == ("contract", "team", "team")
    assert (row["source_id"], row["body"]) == (owed.source_id, SET)
    assert cursor == {catalog_stats.CONTRACT_CURSOR: None}


def test_a_spent_budget_leaves_the_next_namespaces_to_the_next_pass(
    monkeypatch: pytest.MonkeyPatch, cursor: dict[str, Any]
) -> None:
    """Fails when the phase reads a namespace's states once its budget is spent, drops the
    rows of the namespaces it read, or starts the next pass anywhere but at the first
    namespace this one left, so a namespace late in the order is never read."""
    names = ("alpha", "beta", "gamma")
    srcs = [dataclasses.replace(_assigned(), namespace=ns, source_id=f"s-{ns}") for ns in names]
    asked: list[str] = []
    written: list[list[Any]] = []

    async def read_states(org: str, namespace: str, named: dict[str, str]) -> dict[str, Any]:
        asked.append(namespace)
        return {n: {"detail": json.dumps({conformance.REQUALIFY_KEY: OWED})} for n in named}

    async def newest_contracts(orgs: list[str], **_: Any) -> dict[Any, Any]:
        return {}

    async def write_stats(rows: list[Any], **_: Any) -> None:
        written.append([r["namespace"] for r in rows])

    monkeypatch.setattr(catalog_stats.source_store, "read_states", read_states)
    monkeypatch.setattr(catalog_stats.catalog_store, "newest_contracts", newest_contracts)
    monkeypatch.setattr(catalog_stats.catalog_store, "write_stats", write_stats)

    def run(reads: int) -> bool:
        return asyncio.run(catalog_stats.write_contracts(srcs, budget=_Budget(reads)))  # type: ignore[arg-type]

    assert run(1) is False
    assert asked == ["alpha"] and written == [["alpha"]]
    assert cursor == {catalog_stats.CONTRACT_CURSOR: ["acme", "beta"]}
    assert run(2) is False
    assert asked == ["alpha", "beta", "gamma"] and written[-1] == ["beta", "gamma"]
    assert cursor == {catalog_stats.CONTRACT_CURSOR: ["acme", "alpha"]}
    # A namespace the cursor names that no longer holds such a source starts at the next.
    cursor[catalog_stats.CONTRACT_CURSOR] = ["acme", "bravo"]
    assert run(3) is True
    assert asked[-3:] == ["gamma", "alpha", "beta"]
    assert cursor == {catalog_stats.CONTRACT_CURSOR: None}


def test_a_failed_insert_leaves_the_cursor_where_the_pass_began(
    monkeypatch: pytest.MonkeyPatch, cursor: dict[str, Any]
) -> None:
    """Fails when a pass whose insert failed still moves the cursor past the namespaces it
    read, so their rows wait until the sweep comes round again."""
    srcs = [
        dataclasses.replace(_assigned(), namespace=ns, source_id=f"s-{ns}")
        for ns in ("alpha", "beta")
    ]

    async def read_states(org: str, namespace: str, named: dict[str, str]) -> dict[str, Any]:
        return {n: {"detail": json.dumps({conformance.REQUALIFY_KEY: OWED})} for n in named}

    async def newest_contracts(orgs: list[str], **_: Any) -> dict[Any, Any]:
        return {}

    async def write_stats(rows: list[Any], **_: Any) -> None:
        raise RuntimeError("insert refused")

    monkeypatch.setattr(catalog_stats.source_store, "read_states", read_states)
    monkeypatch.setattr(catalog_stats.catalog_store, "newest_contracts", newest_contracts)
    monkeypatch.setattr(catalog_stats.catalog_store, "write_stats", write_stats)
    cursor[catalog_stats.CONTRACT_CURSOR] = ["acme", "alpha"]
    with pytest.raises(RuntimeError):
        asyncio.run(catalog_stats.write_contracts(srcs, budget=_Budget(1)))  # type: ignore[arg-type]
    assert cursor == {catalog_stats.CONTRACT_CURSOR: ["acme", "alpha"]}


def test_the_contract_phase_waits_for_the_fleet_and_a_failure_stops_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the phase reads before every replica runs the stats table's migration,
    raises a failed read or write into the pass, or leaves a namespace without marking
    the pass behind."""
    calls: list[str] = []
    noted: list[str] = []

    async def fleet() -> bool:
        calls.append("fleet")
        return ready

    async def sources(reads: Any, refused: Any) -> list[Any]:
        calls.append("sources")
        return []

    async def write(srcs: Any, *, budget: Any) -> bool:
        if failing:
            raise RuntimeError("insert refused")
        return False

    monkeypatch.setattr(catalog_leg.catalog_stats, "require_stats_fleet", fleet)
    monkeypatch.setattr(catalog_leg, "probe_sources", sources)
    monkeypatch.setattr(catalog_leg.catalog_stats, "write_contracts", write)
    monkeypatch.setattr(
        catalog_leg.pass_context, "note_failure", lambda e, what: noted.append(what)
    )

    def phase() -> catalog_leg.Tally:
        tally = catalog_leg.Tally()
        asyncio.run(catalog_leg.contract_phase(object(), None, stop_at=0.0, tally=tally))  # type: ignore[arg-type]
        return tally

    ready, failing = False, True
    assert not phase().behind
    assert calls == ["fleet"] and noted == []
    ready = True
    assert not phase().behind
    assert calls == ["fleet", "fleet", "sources"] and noted == ["catalog contract"]
    failing = False
    assert phase().behind and noted == ["catalog contract"]


def test_the_contract_phase_leaves_the_refresh_phase_most_of_its_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the contract phase may read sync states past CONTRACT_SHARE of the time
    to the refresh phase's stop, so many worker namespaces, or one slow state read, leave
    the refresh phase after it no time."""
    budgets: list[Any] = []

    async def fleet() -> bool:
        return True

    async def sources(reads: Any, refused: Any) -> list[Any]:
        return []

    async def write(srcs: Any, *, budget: Any) -> bool:
        budgets.append(budget)
        return True

    monkeypatch.setattr(catalog_leg.catalog_stats, "require_stats_fleet", fleet)
    monkeypatch.setattr(catalog_leg, "probe_sources", sources)
    monkeypatch.setattr(catalog_leg.catalog_stats, "write_contracts", write)
    stop_at = time.monotonic() + 100.0
    tally = catalog_leg.Tally()
    asyncio.run(catalog_leg.contract_phase(object(), None, stop_at=stop_at, tally=tally))  # type: ignore[arg-type]
    [budget] = budgets
    share = (budget.stop_after - budget.started) / (stop_at - budget.started)
    assert share == pytest.approx(catalog_leg.CONTRACT_SHARE) and 0 < share < 1
    assert not tally.behind


def test_the_gauge_is_one_unlabelled_census_point(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the probe reads another statement than its authority's, or is not
    registered census-only."""
    sent: list[str] = []

    class _Client:
        def query(self, sql: str) -> object:
            sent.append(sql)
            return type("R", (), {"result_rows": [(3,)]})()

    monkeypatch.setattr(otel_probes, "_probe_client", _Client)
    monkeypatch.setattr(otel_probes.pg, "enabled", lambda: False)
    assert otel_probes._probe_requalify() == {"requalify_sources": [(3.0, {})]}
    monkeypatch.setattr(otel_probes.pg, "enabled", lambda: True)
    otel_probes._probe_requalify()
    assert sent == [otel_probes._REQUALIFY_SQL, otel_probes._REQUALIFY_PG_SQL]
    # Under Postgres the registry's ClickHouse rows are a frozen copy: never read.
    assert "knowledge_sources" not in otel_probes._REQUALIFY_PG_SQL
    assert "knowledge_sources FINAL" in otel_probes._REQUALIFY_SQL
    probes = otel_probes._state_gauge_probes()
    assert getattr(probes["requalify_probe"], "__wrapped__", None) is not None
    meter = _Meter()
    metrics_gauges.register_state_gauges(meter, ch_probe=dict)
    assert "loom.source.requalify_sources" not in meter.gauges
    meter = _Meter()
    metrics_gauges.register_state_gauges(meter, ch_probe=dict, requalify_probe=dict)
    assert meter.units["loom.source.requalify_sources"] == "{source}"


_SOURCE = "11111111-2222-4333-8444-555555555555"


def _contract(source_id: str, body: str, age: str) -> str:
    return (
        "INSERT INTO loom.knowledge_source_stats (org, namespace, source_id, home_namespace,"
        " source_name, kind, computed_at, body) VALUES "
        f"('acme', 'team', '{source_id}', 'team', 'wiki', 'contract', now64(3) - {age}, '{body}')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("postgres", [False, True])
def test_the_census_counts_newest_set_rows_of_sources_still_refreshed(postgres: bool) -> None:
    """Fails when an older row that set `requalify` is counted over a newer one that
    cleared it, or a row no pass has rewritten for two days is; ClickHouse-only also
    leaves out a removed source at once."""
    lost = '{"requalify": {"digest": "ab", "words": ["listing"]}}'
    rows = run(
        [
            ddl("knowledge_source_stats"),
            ddl("knowledge_sources"),
            "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, kind, active)"
            f" VALUES ('acme', 'team', 'wiki', '{_SOURCE}', '', true),"
            " ('acme', 'team', 'fixed', '22222222-2222-4333-8444-555555555555', '', true)",
            _contract(_SOURCE, lost, "INTERVAL 1 HOUR"),
            _contract(_SOURCE, '{"requalify": null}', "INTERVAL 3 HOUR"),
            _contract("22222222-2222-4333-8444-555555555555", lost, "INTERVAL 3 HOUR"),
            _contract(
                "22222222-2222-4333-8444-555555555555", '{"requalify": null}', "INTERVAL 1 HOUR"
            ),
            _contract("removed-source", lost, "INTERVAL 1 HOUR"),
            _contract("stale-source", lost, "INTERVAL 3 DAY"),
        ],
        otel_probes._REQUALIFY_PG_SQL if postgres else otel_probes._REQUALIFY_SQL,
    )
    assert rows == [{"sources": 2 if postgres else 1}]
