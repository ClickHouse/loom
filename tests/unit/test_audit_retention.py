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


def _landed(at: datetime, after: int, held: int | None) -> Note:
    return Note(at, LANDED, None, after, held)


def test_a_longer_retention_keeps_the_rows_the_shorter_one_wrote_only_to_their_expiry() -> None:
    """7 days, then 30 landed 2 days ago: a part written before keeps its 7-day expiry, so
    the log holds every row from 7 days ago, not 30; 15 days on, from the landing. Until
    its `landed` row, the same from the export's time; a shorter one later keeps the
    bound; an unknown retention before holds from the landing; forever after 14 days
    keeps 14 days, then from its landing."""
    at = NOW
    landed = at - 2 * DAY
    # The 7 days proved again before the raise.
    raised = [_landed(landed - 3 * DAY, 7, 7), _issued(landed, 7, 30), _landed(landed, 30, 7)]
    assert audit_retention.kept_from(raised, 30, at) == at - 7 * DAY
    assert audit_retention.kept_from(raised, 30, at + 15 * DAY) == landed
    # Past 30 days of it, the retention's own bound.
    assert audit_retention.kept_from(raised, 30, at + 40 * DAY) == at + 10 * DAY
    # No landed row yet: it may land at any time up to the export.
    assert audit_retention.kept_from(raised[:2], 30, at) == at - 7 * DAY
    # Lowered to 14 after: the 7 days still bound it.
    lowered = [*raised, _issued(at - DAY, 30, 14), _landed(at - DAY, 14, 14)]
    assert audit_retention.kept_from(lowered, 14, at) == at - 7 * DAY
    assert audit_retention.kept_from(lowered, 14, at + 15 * DAY) == at + DAY
    # Not known before: from the landing.
    unknown = [_issued(at - 2 * DAY, None, 30), _landed(at - DAY, 30, None)]
    assert audit_retention.kept_from(unknown, 30, at) == at - DAY
    # For good after 14 days.
    forever = [_landed(landed - 3 * DAY, 14, 14), _issued(landed, 14, 0), _landed(landed, 0, 14)]
    assert audit_retention.kept_from(forever, 0, at) == at - 14 * DAY
    assert audit_retention.kept_from(forever, 0, at + 40 * DAY) == landed
    # For good from a first proof, and a lowering from it: no bound from them.
    first = Note(at - 400 * DAY, SEEN, None, 0)
    assert audit_retention.kept_from([first], 0, at) == first.at
    proved = [_landed(at - 400 * DAY, 0, 0)]
    assert audit_retention.kept_from(proved, 0, at) == datetime(1970, 1, 1, tzinfo=UTC)
    lowering = [*proved, _issued(landed, 0, 7), _landed(landed, 7, 7)]
    assert audit_retention.kept_from(lowering, 7, at) == at - 7 * DAY


def test_a_record_with_no_proof_left_proves_nothing() -> None:
    """The record's rows leave with the log's TTL: 7 days, then an ALTER to 30 whose
    pass stopped before its `landed` row, and its `issued` row left with its part. No row
    says when the 30 days landed, so the bound is the export's time, whatever the TTL
    installed, until a pass proves it again; and from that proof on. A proof again of
    the same days keeps the bound."""
    at = NOW
    for installed in (0, 7, 30):
        assert audit_retention.kept_from([], installed, at) == at
    seen = [Note(at - DAY, SEEN, None, 30)]
    assert audit_retention.kept_from(seen, 30, at) == at - DAY
    assert audit_retention.kept_from(seen, 30, at + 40 * DAY) == at + 10 * DAY
    again = [*seen, _landed(at + 14 * DAY, 30, 30)]
    assert audit_retention.kept_from(again, 30, at + 20 * DAY) == at - DAY
    # Only `issued` rows left, and a pass that changes the TTL again proves the new days
    # knowing nothing before its row: what the first row read may have changed since a
    # proof left. From that proof, not the export less 14 days.
    issued = [_issued(at - 3 * DAY, 30, 14), _landed(at - 3 * DAY, 14, None)]
    assert audit_retention.kept_from(issued, 14, at) == at - 3 * DAY
    assert audit_retention.kept_from(issued[:1], 14, at) == at
    # A proof again that the earlier one vouched for keeps the retention's bound.
    assert audit_retention.kept_from([_landed(at - DAY, 30, 30)], 30, at) == at - 30 * DAY


def test_a_change_holds_the_shortest_retention_any_row_names_since_the_last_proof() -> None:
    """A change whose ALTER never landed, then another that did: the shortest retention
    either row names holds the rows written before, not the export's time. Two passes
    over each other: the 7 days the one sent stand behind the 60 the other landed after
    it, and the 60 no row explains is from its own time. A stretch that ends where it
    began is closed by a proof of the same days. A TTL the record does not explain, and
    a row that read days nothing named, count from their own time."""
    at = NOW + 40 * DAY
    t0 = NOW
    moved = t0 + timedelta(minutes=5)
    superseded = [_issued(t0, 7, 30), _issued(moved, 7, 60), _landed(moved, 60, 7)]
    assert audit_retention.kept_from(superseded, 60, at) == moved
    overlapped = [
        _landed(t0 - 10 * DAY, 30, 30),
        _issued(t0, 30, 60),
        _issued(t0 + timedelta(seconds=1), 30, 7),
        _landed(t0 + timedelta(seconds=2), 7, 7),
        Note(t0 + timedelta(seconds=3), SEEN, None, 60),
    ]
    assert audit_retention.kept_from(overlapped, 60, t0 + DAY) == t0 + timedelta(seconds=3)
    assert audit_retention.kept_from(overlapped[:4], 7, at) == at - 7 * DAY
    # 30, then 7 and back to 30 between two proofs: from the second proof, then its 30.
    back = [
        _landed(t0, 30, 30),
        _issued(t0 + DAY, 30, 7),
        _issued(t0 + 2 * DAY, 7, 30),
        _landed(t0 + 2 * DAY, 30, 7),
    ]
    assert audit_retention.kept_from(back, 30, at) == at - 30 * DAY
    assert audit_retention.kept_from(back[:3], 30, at) == at - 7 * DAY
    # Found at 14 with 30 the last landed: from the export's time.
    landed = [_landed(t0 - 3 * DAY, 7, 7), _issued(t0, 7, 30), _landed(t0, 30, 7)]
    assert audit_retention.kept_from(landed, 14, at) == at
    # A row that read 1 day where 7 was proved: a change no row records, from its proof.
    unexplained = [_landed(t0, 7, 7), _issued(t0 + DAY, 1, 30), _landed(t0 + DAY, 30, None)]
    assert audit_retention.kept_from(unexplained, 30, t0 + 2 * DAY) == t0 + DAY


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


def _audit_log_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reconcile pass over the audit log alone, with no stamps and no org defaults:
    clickhouse-local starts a process for each statement."""

    async def none(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    audit_log = tuple(t for t in retention_overrides.TARGETS if t.table == "loom.audit_log")
    monkeypatch.setattr(retention_overrides, "TARGETS", audit_log)
    monkeypatch.setattr(retention_overrides, "backfilled_stamps", none)
    monkeypatch.setattr(retention_overrides, "fetch_org_defaults", none)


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

    _audit_log_alone(monkeypatch)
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
    assert rows[-1].held == 7
    record = await restore_carry._audit_record(ch)
    assert record is not None and record[0] == 30
    # The first pass found no proof: nothing before its rows is known. A part written
    # under 7 days keeps that expiry: from the first proof, then from the landing.
    assert rows[1].held is None
    assert audit_retention.kept_from(record[1], 30, landed + DAY) == rows[1].at
    assert audit_retention.kept_from(record[1], 30, landed + 9 * DAY) == landed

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
    assert [(n.step, n.after, n.held) for n in rows[-2:]] == [(ISSUED, 60, None), (LANDED, 60, 30)]
    assert audit_retention.kept_from(rows, 60, at) == rows[-1].at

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
    # An issued row whose ALTER never went, and passes that send it again: one row, and
    # no proof until the next is due; the stretch holds at 3 days.
    for _ in range(3):
        await audit_retention.note_issued(ch, 14)
        await audit_retention.note_seen(ch)
    rows = await audit_retention.notes(ch)
    assert [(n.step, n.after, n.held) for n in rows[-2:]] == [(SEEN, 3, None), (ISSUED, 14, None)]
    assert audit_retention.kept_from(rows, 3, rows[-1].at + DAY) == rows[-2].at
    # Set by hand to 1 day between passes, then 30: the row that read 1 names a change no
    # row records, so the stretch's shortest is not known and the bound is its landing.
    await ch.execute("ALTER TABLE loom.audit_log MODIFY TTL ts + INTERVAL 1 DAY")
    rows = await run(30)
    assert [(n.step, n.before, n.after, n.held) for n in rows[-2:]] == [
        (ISSUED, 1, 30, None),
        (LANDED, None, 30, None),
    ]
    assert audit_retention.kept_from(rows, 30, rows[-1].at + DAY) == rows[-1].at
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


@needs_clickhouse
@pytest.mark.stamp_clauses  # the real record of the table defaults and of the audit log
@pytest.mark.asyncio
async def test_a_part_written_under_the_shorter_retention_drops_at_its_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On clickhouse-local: a receipt written under 7 days still leaves at 7 days once 30
    are installed, as its part recorded, and the bound the record gives is after it."""
    import asyncio

    from server.observability.audit import audit_row

    _audit_log_alone(monkeypatch)
    ch = KeptCH(tmp_path, ddl("audit_log"), ddl("retention_tables"))
    await ch.execute("ALTER TABLE loom.audit_log MODIFY SETTING merge_with_ttl_timeout = 0")

    async def run(days: int) -> None:
        settings_obj = _Settings(retention_audit_log_days=days)
        await retention_overrides.apply(settings_obj, ch, namespace_overrides=[], leader=True)

    await run(7)
    # Due 10 seconds on: longer than the insert and the pass to 30 take on a loaded runner.
    old = datetime.now(UTC) - 7 * DAY + timedelta(seconds=10)
    await ch.insert("loom.audit_log", [audit_row("erasure.completed", "o", "n", "a", {}, ts=old)])
    receipts = "SELECT count() AS n FROM loom.audit_log WHERE event_type = 'erasure.completed'"
    await run(30)
    assert await ch.query_all(receipts) == [{"n": 1}]  # still there once 30 are installed
    await asyncio.sleep(max(0.0, (old + 7 * DAY - datetime.now(UTC)).total_seconds()) + 1)
    await ch.execute("OPTIMIZE TABLE loom.audit_log")
    assert await ch.query_all(receipts) == [{"n": 0}]
    rows = await audit_retention.notes(ch)
    assert audit_retention.kept_from(rows, 30, datetime.now(UTC)) > old


@needs_clickhouse
@pytest.mark.stamp_clauses  # the real record of the table defaults and of the audit log
@pytest.mark.asyncio
async def test_an_alter_that_failed_with_no_proof_before_is_proved_from_its_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On clickhouse-local, with no row yet: 14 days, and an ALTER to 30 that fails. The
    TTL still carries the 14 days its `issued` row read: the pass proves them, knowing
    nothing before its rows, and the bound is that proof, not the export less 14 days."""
    _audit_log_alone(monkeypatch)
    ch = KeptCH(tmp_path, ddl("audit_log"), ddl("retention_tables"))
    await ch.execute("ALTER TABLE loom.audit_log MODIFY TTL ts + INTERVAL 14 DAY")
    execute = ch.execute

    async def refused(sql: str, *args: Any, **kwargs: Any) -> None:
        if "MODIFY TTL" in sql:
            raise RuntimeError("Code: 517. the ALTER is not assigned yet")
        await execute(sql, *args, **kwargs)

    monkeypatch.setattr(ch, "execute", refused)
    await retention_overrides.apply(
        _Settings(retention_audit_log_days=30), ch, namespace_overrides=[], leader=True
    )
    rows = await audit_retention.notes(ch)
    steps = [(n.step, n.before, n.after, n.held) for n in rows]
    assert steps == [(ISSUED, 14, 30, None), (LANDED, None, 14, None)]
    at = rows[0].at + DAY
    assert audit_retention.kept_from(rows, 14, at) == rows[1].at


@needs_clickhouse
@pytest.mark.stamp_clauses  # the real record of the table defaults and of the audit log
@pytest.mark.asyncio
async def test_days_two_rows_read_where_nothing_named_them_get_a_seen_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On clickhouse-local: 30 days proved, then 14 set by hand, which two `issued` rows
    of passes over each other read before any pass checked the TTL. Neither explains it:
    a `seen` row follows. A later pass sends the same change with no row of its own."""
    _audit_log_alone(monkeypatch)
    ch = KeptCH(tmp_path, ddl("audit_log"), ddl("retention_tables"))
    await retention_overrides.apply(
        _Settings(retention_audit_log_days=30), ch, namespace_overrides=[], leader=True
    )
    await ch.execute("ALTER TABLE loom.audit_log MODIFY TTL ts + INTERVAL 14 DAY")
    await audit_retention.note_issued(ch, 30)
    # A pass over it at the same time, which read the record before the first row.
    await audit_retention._write(ch, {"step": ISSUED, "before_days": 14, "after_days": 30})
    await audit_retention.note_issued(ch, 30)  # a later pass's: one is written
    await audit_retention.note_seen(ch)
    rows = await audit_retention.notes(ch)
    assert [(n.step, n.before, n.after) for n in rows[1:]] == [
        (LANDED, None, 30),
        (ISSUED, 14, 30),
        (ISSUED, 14, 30),
        (SEEN, None, 14),
    ]


def test_a_record_whose_newest_proof_is_a_day_old_is_not_whole() -> None:
    """A row leaves no earlier than a day after it was written, so the record is whole
    after a proof younger than that. An older proof may outlive the rows written after
    it, whose parts merged away first: 90 days proved, lowered to 30 by rows that left,
    and 90 set again by hand while no pass ran. The bound is then the export itself."""
    at = NOW
    proved = [_landed(at - 50 * DAY, 90, 90)]
    assert audit_retention.kept_from(proved, 90, at) == at - 90 * DAY
    assert audit_retention.held_from(proved, 90, at) == at
    assert audit_retention.held_from([], 90, at) == at
    fresh = [*proved, _landed(at - DAY + timedelta(seconds=1), 90, 90)]
    assert audit_retention.held_from(fresh, 90, at) == at - 90 * DAY
    assert audit_retention.held_from(fresh, 90, at + timedelta(seconds=1)) == at + timedelta(
        seconds=1
    )
    # `issued` rows after a fresh proof are whole too.
    raised = [_landed(at - DAY / 2 - timedelta(hours=1), 7, 7), _issued(at - DAY / 2, 7, 30)]
    assert audit_retention.held_from(raised, 30, at) == at - 7 * DAY


@needs_clickhouse
@pytest.mark.stamp_clauses  # the real record of the table defaults and of the audit log
@pytest.mark.asyncio
async def test_a_pass_proves_the_ttl_again_and_after_its_rows_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On clickhouse-local, through the reconcile pass, on a server clock that moves on:
    a log no change reached gets a first `seen` row, which knows nothing before it, and a
    `landed` row again 12 hours after the last proof, kept for good or not. A pass that
    finds its newest proof a day old writes a proof that knows nothing before its rows,
    since rows written after the old one may have left. Raised from 7 days to 30 by a
    pass that stopped before its `landed` row, whose rows then left with their parts: the
    export proves nothing, and the next pass proves the 30 days from its own time."""
    from server.observability import audit

    _audit_log_alone(monkeypatch)
    ch = KeptCH(tmp_path, ddl("audit_log"), ddl("retention_tables"))
    clock = audit_retention.server_now
    ahead = [timedelta(0)]

    async def now(c: Any) -> datetime:
        return await clock(c) + ahead[0]

    monkeypatch.setattr(audit_retention, "server_now", now)

    async def run(days: int, later: timedelta = timedelta(0)) -> list[Note]:
        ahead[0] += later
        settings_obj = _Settings(retention_audit_log_days=days)
        await retention_overrides.apply(settings_obj, ch, namespace_overrides=[], leader=True)
        return await audit_retention.notes(ch)

    rows = await run(0)
    assert [(n.step, n.after, n.held) for n in rows] == [(SEEN, 0, None)]
    assert audit_retention.kept_from(rows, 0, rows[0].at + DAY) == rows[0].at
    every = audit_retention.PROVE_EVERY
    assert len(await run(0, every - timedelta(minutes=1))) == 1
    rows = await run(0, timedelta(minutes=1))
    assert [(n.step, n.after, n.held) for n in rows[1:]] == [(LANDED, 0, 0)]
    rows = await run(8)
    assert [(n.step, n.after, n.held) for n in rows[2:]] == [(ISSUED, 8, None), (LANDED, 8, 8)]
    assert len(await run(8, every - timedelta(minutes=1))) == 4
    rows = await run(8, timedelta(minutes=1))
    assert [(n.step, n.after, n.held) for n in rows[4:]] == [(LANDED, 8, 8)]
    # No pass for a day: the next one's proof knows nothing before it.
    rows = await run(8, DAY)
    assert [(n.step, n.after, n.held) for n in rows[5:]] == [(SEEN, 8, None)]
    assert audit_retention.held_from(rows, 8, rows[-1].at + DAY / 2) == rows[-1].at

    # Another store raised from 7 days to 30, its pass stopped before the `landed` row,
    # and every row of the record left with its part: the export proves nothing.
    (tmp_path / "raised").mkdir()
    ch = KeptCH(tmp_path / "raised", ddl("audit_log"), ddl("retention_tables"))
    assert [n.step for n in await run(7)] == [ISSUED, LANDED]
    real = audit.emit_strict

    async def landed_fails(event_type: str, **kwargs: Any) -> str:
        if kwargs["subject"]["step"] == LANDED:
            raise RuntimeError("the pass stopped")
        return await real(event_type, **kwargs)

    monkeypatch.setattr(audit, "emit_strict", landed_fails)
    assert (await run(30))[-1].step == ISSUED
    monkeypatch.setattr(audit, "emit_strict", real)
    await ch.execute(
        "ALTER TABLE loom.audit_log DELETE WHERE event_type = {e:String} "
        "SETTINGS mutations_sync = 2",
        params={"e": audit_retention.EVENT},
    )
    assert await audit_retention.notes(ch) == []
    at = datetime.now(UTC) + ahead[0] + 15 * DAY
    assert audit_retention.held_from([], 30, at) == at
    rows = await run(30)
    assert [(n.step, n.after, n.held) for n in rows] == [(SEEN, 30, None)]
    assert audit_retention.kept_from(rows, 30, at) == rows[0].at
