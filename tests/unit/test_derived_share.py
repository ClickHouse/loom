"""The deleted-row share of the derived tables: the closed table list against the schema,
the pass that reads each table and publishes its share, and the gauges that report the
readings only from the workers' lease holder, by table alone. No ClickHouse."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.store import derived_share
from server.knowledge.store.derived_share import DERIVED_TABLES, TableShare
from server.knowledge.workers import derived_share as worker
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import leader, pass_context
from tests.unit.clock_fake import ManualClock

SCHEMA = Path(__file__).resolve().parents[2] / "schemas" / "schema.sql"
GAUGES = (
    "loom.derived_table.deleted_share",
    "loom.derived_table.deleted_rows",
    "loom.derived_table.deleted_share_alert",
)


def test_every_derived_table_is_in_the_schema_with_its_tombstone_column() -> None:
    schema = SCHEMA.read_text(encoding="utf-8")
    for table, deleted in DERIVED_TABLES.items():
        head = f"CREATE TABLE IF NOT EXISTS loom.{table}\n"
        assert head in schema, table
        body = schema.split(head, 1)[1].split(";", 1)[0]
        if deleted.startswith("removed"):
            assert "`removed` UInt8" in body, table
        else:
            assert re.search(r"`state` Enum8\([^)]*'retired'", body), table


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def query_one(self, sql: str, params: Any = None) -> Any:
        self.calls.append(sql)
        return None


async def test_a_table_outside_the_list_sends_nothing() -> None:
    ch = _Recorder()
    with pytest.raises(KeyError):
        await derived_share.table_share("documents", ch=ch)
    assert ch.calls == []


async def test_a_table_with_no_answer_reads_zero() -> None:
    got = await derived_share.table_share("item_links", ch=_Recorder())
    assert got == TableShare("item_links", 0, 0) and got.share == 0.0


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """The pass over fake readings: 150,000 of a million rows of item_links are tombstones
    and 10,000 of every other table's; `failing` names the tables whose read raises.
    `published` records each gauge call, `failures` what the pass noted."""
    state = SimpleNamespace(published=[], failing=set(), failures=[], rec=None)

    async def table_share(table: str) -> TableShare:
        if table in state.failing:
            raise RuntimeError(f"{table} unreadable")
        return TableShare(table, 1_000_000, 150_000 if table == "item_links" else 10_000)

    @contextlib.contextmanager
    def record_pass(_worker: str) -> Iterator[SimpleNamespace]:
        state.rec = SimpleNamespace(outcome={})
        yield state.rec

    monkeypatch.setattr(worker.derived_share, "table_share", table_share)
    monkeypatch.setattr(worker, "record_pass", record_pass)
    monkeypatch.setattr(
        worker.metrics_gauges, "set_derived_share", lambda *a: state.published.append(a)
    )
    monkeypatch.setattr(settings, "knowledge_derived_deleted_share_alert", 0.10)

    async def go() -> dict[str, float | int]:
        ctx = pass_context.begin(worker.WORKER)
        try:
            return await worker.run_pass()
        finally:
            state.failures = list(ctx.failures)
            pass_context.clear()

    state.go = go
    yield state


async def test_the_pass_publishes_each_table_and_counts_those_over_the_threshold(
    run: SimpleNamespace,
) -> None:
    outcome = await run.go()
    assert len(run.published) == len(DERIVED_TABLES) == 6
    assert ("item_links", 0.15, 150_000) in run.published
    assert ("entity_records", 0.01, 10_000) in run.published
    assert outcome == {
        **{f"{t}_share": 0.01 for t in DERIVED_TABLES},
        "item_links_share": 0.15,
        "tables_checked": 6,
        "over_alert": 1,
        "failed": 0,
    }
    assert run.rec.outcome == outcome
    assert run.failures == []


async def test_an_unreadable_table_leaves_the_others_published(run: SimpleNamespace) -> None:
    run.failing = {"address_aliases"}
    outcome = await run.go()
    assert len(run.published) == 5
    assert "address_aliases" not in {table for table, *_ in run.published}
    assert "address_aliases_share" not in outcome
    assert (outcome["tables_checked"], outcome["failed"]) == (5, 1)
    assert [(what, cls) for what, cls, _ in run.failures] == [
        ("share of address_aliases", "RuntimeError")
    ]


async def test_a_pass_whose_every_table_fails_still_ends(run: SimpleNamespace) -> None:
    run.failing = set(DERIVED_TABLES)
    outcome = await run.go()
    assert run.published == []
    assert outcome == {"tables_checked": 0, "over_alert": 0, "failed": 6}


async def test_the_threshold_is_read_at_each_pass(
    run: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (await run.go())["over_alert"] == 1
    monkeypatch.setattr(settings, "knowledge_derived_deleted_share_alert", 0.2)
    assert (await run.go())["over_alert"] == 0


def test_no_outcome_key_counts_as_rows_written_or_items_done() -> None:
    from server.workers.status_store import counts

    outcome = {f"{t}_share": 0.5 for t in DERIVED_TABLES}
    outcome |= {"tables_checked": 6, "over_alert": 6, "failed": 0}
    assert counts(outcome) == (0, 6, 0)


class _Meter:
    """Keeps each observable gauge's callback by name."""

    def __init__(self) -> None:
        self.callbacks: dict[str, Any] = {}

    def create_observable_gauge(self, name: str, callbacks: list[Any], **_: Any) -> None:
        (self.callbacks[name],) = callbacks

    def read(self, name: str) -> list[tuple[float, dict[str, Any]]]:
        return [(o.value, dict(o.attributes or {})) for o in self.callbacks[name](None)]


@pytest.fixture
def meter(monkeypatch: pytest.MonkeyPatch) -> _Meter:
    monkeypatch.setattr(metrics_gauges, "_derived_shares", {})
    made = _Meter()
    metrics_gauges._register_derived_share_gauges(made)
    assert set(made.callbacks) == set(GAUGES)
    return made


def test_fresh_readings_are_reported_only_by_the_lease_holder(
    meter: _Meter, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(metrics_gauges.time, "time", clock.time)
    monkeypatch.setattr(settings, "knowledge_derived_deleted_share_alert", 0.25)
    assert [meter.read(name) for name in GAUGES] == [[], [], []]  # nothing read yet
    metrics_gauges.set_derived_share("item_links", 0.15, 200_000)

    monkeypatch.setattr(leader, "_CURRENT", SimpleNamespace(held=True))
    assert meter.read(GAUGES[0]) == [(0.15, {"table": "item_links"})]
    assert meter.read(GAUGES[1]) == [(200_000, {"table": "item_links"})]
    assert meter.read(GAUGES[2]) == [(0.25, {})]

    monkeypatch.setattr(leader, "_CURRENT", SimpleNamespace(held=False))
    assert [meter.read(name) for name in GAUGES] == [[], [], []]

    monkeypatch.setattr(leader, "_CURRENT", SimpleNamespace(held=True))
    clock.advance(3 * 3600 + 1)
    assert [meter.read(name) for name in GAUGES] == [[], [], []]


def test_a_process_without_a_lease_reports_its_readings(
    meter: _Meter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leader, "_CURRENT", None)
    metrics_gauges.set_derived_share("entity_records", 1.5, -3)  # clamped into range
    assert meter.read(GAUGES[0]) == [(1.0, {"table": "entity_records"})]
    assert meter.read(GAUGES[1]) == [(0, {"table": "entity_records"})]


def test_the_gauges_carry_only_the_table_label(
    meter: _Meter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leader, "_CURRENT", None)
    for n, table in enumerate(DERIVED_TABLES):
        metrics_gauges.set_derived_share(table, n / 10, n * 1000)
    for name in GAUGES[:2]:
        attributes = [labels for _, labels in meter.read(name)]
        assert len(attributes) == len(DERIVED_TABLES)
        assert all(set(labels) == {"table"} for labels in attributes)
        assert {labels["table"] for labels in attributes} <= set(DERIVED_TABLES)
    assert meter.read(GAUGES[2])[0][1] == {}
