"""The audit log's record of its retention changes (`server/storage/audit_retention.py`):
the days its installed TTL deletes after, the rows the reconcile pass writes around its
ALTER, and from when the log holds every row by them."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.storage import audit_retention, retention_overrides
from server.storage.audit_retention import ISSUED, LANDED, SEEN, Note
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)


def test_the_installed_days_are_the_global_delete_alone() -> None:
    """A clause the pass composes: one global delete and any moves, none for good. Any
    other delete, a second one, or a conditional one is not known."""
    assert audit_retention.delete_days("") == 0
    assert audit_retention.delete_days("ts + toIntervalDay(7)") == 7
    moves = (
        "ts + toIntervalDay(30), multiIf((org = 'o') AND (namespace = 'n, x'), "
        "ts + toIntervalDay(3), ts + toIntervalDay(9)) TO VOLUME 'warm'"
    )
    assert audit_retention.delete_days(moves) == 30
    assert audit_retention.delete_days("ts + toIntervalDay(9) TO DISK 'cold'") == 0
    for unknown in (
        "ts + toIntervalDay(7) WHERE org = 'x'",
        "toDateTime64(ts, 3) + toIntervalDay(7)",
        "ts + toIntervalDay(7), ts + toIntervalDay(9)",
        "multiIf(org = 'o', ts + toIntervalDay(3), ts + toIntervalDay(9))",
        "ts + toIntervalDay(0)",
        "ts + toIntervalDay(7), ts + toIntervalDay(1) TO VOLUME 'o\\', x', ts",
    ):
        assert audit_retention.delete_days(unknown) is None, unknown
    escaped = "ts + toIntervalDay(9) TO VOLUME 'o\\', x', ts + toIntervalDay(7)"
    assert audit_retention.delete_days(escaped) == 7


def _issued(at: datetime, before: int | None, after: int) -> Note:
    return Note(at, ISSUED, before, after)


def _landed(at: datetime, after: int) -> Note:
    return Note(at, LANDED, None, after)


def test_a_longer_retention_keeps_from_its_landing_less_the_shorter_one() -> None:
    """7 days, then 30 landed 2 days ago: every row from 9 days ago, not 30. Until its
    `landed` row, from the export's own time; a shorter one later keeps it; an unknown
    retention before keeps from the landing itself; forever keeps from what the last
    finite one did."""
    at = NOW
    raised = [_issued(at - 2 * DAY, 7, 30), _landed(at - 2 * DAY, 30)]
    assert audit_retention.kept_from(raised, 30, at) == at - 9 * DAY
    # Past 30 days of it, the retention's own bound.
    assert audit_retention.kept_from(raised, 30, at + 40 * DAY) == at + 10 * DAY
    # No landed row yet: it may land at any time up to the export.
    assert audit_retention.kept_from(raised[:1], 30, at) == at - 7 * DAY
    # Lowered to 14 after: the 30 days' landing still bounds it, then the 14 days' own.
    lowered = [*raised, _issued(at - DAY, 30, 14), _landed(at - DAY, 14)]
    assert audit_retention.kept_from(lowered, 14, at) == at - 9 * DAY
    # Not known before: from the landing.
    unknown = [_issued(at - 2 * DAY, None, 30), _landed(at - DAY, 30)]
    assert audit_retention.kept_from(unknown, 30, at) == at - DAY
    # For good after 14 days: from 14 days before that landing.
    forever = [_issued(at - 2 * DAY, 14, 0), _landed(at - 2 * DAY, 0)]
    assert audit_retention.kept_from(forever, 0, at) == at - 16 * DAY
    # For good from the start, and a lowering from it: no bound from them.
    assert audit_retention.kept_from([], 0, at) == datetime(1970, 1, 1, tzinfo=UTC)
    lowering = [_issued(at - 2 * DAY, 0, 7), _landed(at - 2 * DAY, 7)]
    assert audit_retention.kept_from(lowering, 7, at) == at - 7 * DAY


def test_a_change_holds_the_shortest_retention_any_row_names_since_the_last_proof() -> None:
    """A change whose ALTER never landed, then another that did: the shortest retention
    either row names bounds it, not the export's time. Two passes over each other: the
    7 days the one sent stand behind the 60 the other landed after it, and the 60 no row
    explains is from its own time. A TTL the record does not explain counts from the
    export's time."""
    at = NOW + 40 * DAY
    t0 = NOW
    superseded = [
        _issued(t0, 7, 30),
        _issued(t0 + timedelta(minutes=5), 7, 60),
        _landed(t0 + timedelta(minutes=5), 60),
    ]
    assert audit_retention.kept_from(superseded, 60, at) == t0 + timedelta(minutes=5) - 7 * DAY
    overlapped = [
        _issued(t0, 30, 60),
        _issued(t0 + timedelta(seconds=1), 30, 7),
        _landed(t0 + timedelta(seconds=2), 7),
        Note(t0 + timedelta(seconds=3), SEEN, None, 60),
    ]
    assert audit_retention.kept_from(overlapped, 60, t0 + DAY) == t0 + timedelta(seconds=3)
    assert audit_retention.kept_from(overlapped[:3], 7, at) == at - 7 * DAY
    # Found at 14 with 30 the last landed: from the export's time.
    landed = [_issued(t0, 7, 30), _landed(t0, 30)]
    assert audit_retention.kept_from(landed, 14, at) == at


@dataclass
class _Settings:
    """The settings `retention_overrides.apply` reads, the audit log's retention set."""

    retention_audit_log_days: int = 0

    def __getattr__(self, name: str) -> Any:
        if name.endswith("_days"):
            return 0
        if name == "tiering_warm_volume_name":
            return "warm"
        raise AttributeError(name)


@needs_clickhouse
@pytest.mark.stamp_clauses  # the real record of the table defaults and of the audit log
@pytest.mark.asyncio
async def test_each_pass_notes_the_audit_logs_retention_around_its_alter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On clickhouse-local, through the reconcile pass: an `issued` row before the ALTER
    that changes the audit log's delete retention, and a `landed` row after; none for an
    unchanged one. A row that fails, or a TTL that cannot be read, holds the ALTER; a
    landed row that fails is written by the next pass; a TTL set by hand gets a `seen`
    row. The export's read of the record gives the bound."""
    from server.cli import restore_carry
    from server.observability import audit

    async def none(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(retention_overrides, "backfilled_stamps", none)
    monkeypatch.setattr(retention_overrides, "fetch_org_defaults", none)
    ch = KeptCH(tmp_path, ddl("audit_log"), ddl("retention_tables"))

    async def run(days: int) -> list[Note]:
        settings_obj = _Settings(retention_audit_log_days=days)
        await retention_overrides.apply(settings_obj, ch, namespace_overrides=[], leader=True)
        return await audit_retention.notes(ch)

    rows = await run(7)
    assert [(n.step, n.before, n.after) for n in rows] == [(ISSUED, 0, 7), (LANDED, None, 7)]
    assert await audit_retention.installed_days(ch) == 7
    rows = await run(7)
    assert len(rows) == 2  # unchanged: no row
    rows = await run(30)
    assert [(n.step, n.before, n.after) for n in rows[2:]] == [(ISSUED, 7, 30), (LANDED, None, 30)]
    landed = rows[-1].at
    assert rows[2].at <= landed
    record = await restore_carry._audit_record(ch)
    assert record is not None and record[0] == 30
    assert audit_retention.kept_from(record[1], 30, landed + DAY) == landed - 7 * DAY

    # The issued row fails: the ALTER waits, and the TTL keeps 30 days.
    real = audit.emit_strict

    async def refused(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("the audit insert failed")

    monkeypatch.setattr(audit, "emit_strict", refused)
    assert len(await run(60)) == 4
    assert await audit_retention.installed_days(ch) == 30
    monkeypatch.setattr(audit, "emit_strict", real)

    # The TTL cannot be read: the ALTER waits too.
    read = retention_overrides.current_ttl

    async def unreadable(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("system.tables could not be read")

    monkeypatch.setattr(retention_overrides, "current_ttl", unreadable)
    assert len(await run(60)) == 4
    monkeypatch.setattr(retention_overrides, "current_ttl", read)
    assert await audit_retention.installed_days(ch) == 30

    # The landed row fails: the bound counts from the export's time until a later pass.
    calls: list[str] = []

    async def landed_fails(event_type: str, **kwargs: Any) -> str:
        calls.append(kwargs["subject"]["step"])
        if kwargs["subject"]["step"] == LANDED:
            raise RuntimeError("the audit insert failed")
        return await real(event_type, **kwargs)

    monkeypatch.setattr(audit, "emit_strict", landed_fails)
    rows = await run(60)
    assert calls == [ISSUED, LANDED] and rows[-1].step == ISSUED
    assert await audit_retention.installed_days(ch) == 60
    at = rows[-1].at + 40 * DAY  # past the 7 days' bound, which the 30 days' landing set
    assert audit_retention.kept_from(rows, 60, at) == at - 30 * DAY
    monkeypatch.setattr(audit, "emit_strict", real)
    rows = await run(60)
    assert [(n.step, n.after) for n in rows[-2:]] == [(ISSUED, 60), (LANDED, 60)]
    assert audit_retention.kept_from(rows, 60, at) == landed - 7 * DAY

    # For good: the TTL removed after its row.
    rows = await run(0)
    assert [(n.step, n.before, n.after) for n in rows[-2:]] == [(ISSUED, 60, 0), (LANDED, None, 0)]
    assert await audit_retention.installed_days(ch) == 0

    # A TTL set by hand, which the pass then keeps: a `seen` row, from its own time.
    await ch.execute("ALTER TABLE loom.audit_log MODIFY TTL ts + INTERVAL 3 DAY")
    rows = await run(3)
    assert (rows[-1].step, rows[-1].after) == (SEEN, 3)
    assert audit_retention.kept_from(rows, 3, rows[-1].at + DAY) == rows[-1].at
    assert len(await run(3)) == len(rows)
    subjects = await ch.query_all(
        "SELECT org, namespace, actor, subject FROM loom.audit_log "
        "WHERE event_type = 'retention.audit_log_ttl' ORDER BY ts"
    )
    assert {(r["org"], r["namespace"], r["actor"]) for r in subjects} == {
        ("-", "-", "retention-reconcile")
    }
    assert json.loads(subjects[0]["subject"]) == {
        "table": "loom.audit_log",
        "step": ISSUED,
        "before_days": 0,
        "after_days": 7,
    }


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_clause_with_moves_reads_as_clickhouse_prints_it(tmp_path: Path) -> None:
    """On clickhouse-local: the clause as `system.tables` prints a delete and a move."""
    ch = KeptCH(tmp_path, ddl("audit_log"))
    await ch.execute(
        "ALTER TABLE loom.audit_log MODIFY TTL ts + INTERVAL 30 DAY DELETE, "
        "multiIf(org = 'o', ts + INTERVAL 1 DAY, ts + INTERVAL 3 DAY) TO DISK 'default'"
    )
    clause = await retention_overrides.current_ttl(ch, "loom.audit_log")
    assert "TO DISK 'default'" in clause and "DELETE" not in clause
    assert await audit_retention.installed_days(ch) == 30


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_record_is_the_reconcile_passs_rows_alone_oldest_first() -> None:
    """On clickhouse-local, against audit_log as schema.sql has it: a row of the same
    event a tenant's org holds, or another event's, is not the record's."""
    from server.observability.audit import audit_row
    from tests.unit import clickhouse_local

    def row(
        at: str, subject: dict[str, Any], org: str = "-", event: str = audit_retention.EVENT
    ) -> str:
        data = audit_row(event, org, org, audit_retention.ACTOR, subject) | {"ts": at}
        line = json.dumps(data, default=str)
        cols = ", ".join(json.loads(line))
        return f"INSERT INTO loom.audit_log ({cols}) SELECT {cols} FROM format(JSONEachRow, $${line}$$)"

    landed = {"table": audit_retention.TABLE, "step": LANDED, "after_days": 30}
    issued = {**landed, "step": ISSUED, "before_days": 7}
    setup = [
        ddl("audit_log"),
        row("2026-01-02 00:00:00.500", landed),
        row("2026-01-02 00:00:00.250", issued),
        row("2026-01-03 00:00:00", {**issued, "before_days": 1}, org="o"),
        row("2026-01-03 00:00:00", issued, event="retention.other"),
    ]
    got = await audit_retention.notes(clickhouse_local.LocalCH(*setup))
    at = datetime(2026, 1, 2, tzinfo=UTC)
    assert got == [
        Note(at + timedelta(milliseconds=250), ISSUED, 7, 30),
        Note(at + timedelta(milliseconds=500), LANDED, None, 30),
    ]
