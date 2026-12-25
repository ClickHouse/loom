"""The statements mode advice reads its signals with: bound parameters only, the sort-key
prefix of each table, a LIMIT, one statement per namespace, and the stats rows' newest
generation read by key alone."""

from __future__ import annotations

import asyncio
import re

import pytest

from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import mode_signals
from server.live.store import audit_reads
from tests.unit.ch_fake import RecordingCH


def _placeholders(sql: str) -> set[str]:
    return set(re.findall(r"\{(\w+):", sql))


def test_the_receipts_read_counts_indexed_reads_of_both_tables_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on("loom.read_receipts", [{"source_id": "s1", "reads": 3}])
    found = asyncio.run(
        mode_signals.source_reads("acme", "eng", ["s2", "s1", "s1"], days=30, ch=ch)
    )
    assert found == {"s1": 3}
    [statement] = ch.statements()
    sql = statement.sql
    for table in ("loom.read_receipts ", "loom.read_receipts_private "):
        assert f"FROM {table}" in sql
    assert sql.count("org = {org:String} AND namespace = {ns:String}") == 2
    assert sql.count("leg = 'indexed'") == 2 and "LIMIT {n:UInt32}" in sql
    assert _placeholders(sql) == set(statement.params) == {"org", "ns", "days", "ids", "n"}
    assert statement.params["ids"] == ["s1", "s2"] and statement.params["n"] == 2


def test_no_source_reads_nothing() -> None:
    assert asyncio.run(mode_signals.source_reads("acme", "eng", [], days=30)) == {}


def test_the_leg_read_uses_the_audit_logs_key_and_binds_each_lag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = (
        RecordingCH().on("loom.audit_log", []).install(monkeypatch, "server.live.store.audit_reads")
    )
    asyncio.run(
        audit_reads.leg_signals("acme", "eng", days=30, lags={"s2": 0, "s1": 600}, deadline_ms=0)
    )
    [statement] = ch.statements()
    sql = " ".join(statement.sql.split())
    assert (
        "WHERE org = {org:String} AND namespace = {ns:String} AND event_type = 'live.leg' "
        "AND ts >= now64(3) - toIntervalDay({days:UInt16})"
    ) in sql
    assert "NOT JSONExtractBool(subject, 'private')" in sql
    assert "GROUP BY source_id LIMIT {limit:UInt32}" in sql
    assert _placeholders(sql) == set(statement.params)
    # A lag and a deadline are at least a second and a millisecond: no bucket of zero.
    assert statement.params["ids"] == ["s1", "s2"] and statement.params["lags"] == [600, 1]
    assert statement.params["deadline_ms"] == 1 and statement.params["limit"] == 2
    assert (
        asyncio.run(audit_reads.leg_signals("acme", "eng", days=30, lags={}, deadline_ms=1)) == []
    )


def test_the_spend_read_binds_the_advice_window(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().on("loom.agent_events", [])
    asyncio.run(catalog_store.source_costs("acme", "eng", ["s1"], days=45, ch=ch))
    asyncio.run(catalog_store.source_costs("acme", "eng", ["s1"], ch=ch))
    assert [s.params["days"] for s in ch.statements()] == [45, catalog_store.COST_WINDOW_DAYS]


def test_the_advice_clock_reads_the_newest_generation_by_key_alone() -> None:
    ch = RecordingCH().on("kind = 'advice'", [])
    asyncio.run(catalog_store.advised_at(["b", "a", "a"], ch=ch))
    [statement] = ch.statements()
    assert "body" not in statement.sql and "max(computed_at)" in statement.sql
    assert "namespace = home_namespace" in statement.sql
    assert _placeholders(statement.sql) == set(statement.params) == {"orgs", "limit"}
    assert statement.params["orgs"] == ["a", "b"]
