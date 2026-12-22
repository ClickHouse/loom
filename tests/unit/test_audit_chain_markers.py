"""Every receipt delete writes the audit chain's erased markers first, with the delete's
own predicate, so a recount of a sealed window reads the removal as an erasure; the
verifier's expired markers advance each stream's coverage at most once per pass and never
back. The statements run on clickhouse-local when the binary is installed."""

from __future__ import annotations

import ast
import asyncio
import inspect
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.erasure.store import org_scope, removal_markers
from server.erasure.store import steps_ledgers as ledger_steps
from server.insights.domain import audit_chain as chain
from server.insights.domain import audit_checkpoints as svc
from server.insights.store import audit_markers
from server.memory.store import read_receipts
from server.settings import settings
from server.settings.catalog import receipt_retention_cap_days
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import KeptCH, ddl, migration

T0 = datetime(2026, 12, 1, 10, 0, 0)
H = 3600
APPLIED = T0 - timedelta(minutes=30)  # the chain's migration was applied then

needs_ch = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed"
)


def test_the_receipt_tables_are_named_alike_everywhere() -> None:
    assert chain.RECEIPT_TABLES == (read_receipts.TABLE, read_receipts.PRIVATE_TABLE)
    assert chain.MARKERS == "loom.audit_removal_markers"


def _calls(fn: Any) -> set[str]:
    tree = ast.parse(inspect.getsource(fn).lstrip())
    return {
        getattr(n.func, "attr", getattr(n.func, "id", ""))
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
    }


def test_every_receipt_delete_goes_through_the_marking_helper() -> None:
    """No step deletes a receipt but through `_delete_receipts`, which marks first; the
    org deletion marks its receipt tables itself."""
    source = Path(ledger_steps.__file__).read_text()
    deleters = [
        n.name
        for n in ast.parse(source).body
        if isinstance(n, ast.AsyncFunctionDef) and n.name != "_delete_receipts"
    ]
    for name in deleters:
        fn = getattr(ledger_steps, name)
        calls = _calls(fn)
        body = inspect.getsource(fn)
        reads_receipts = "RECEIPT_TABLES" in body or "read_receipts" in body
        deletes = {"delete_scoped", "count_then_mutate", "run_lightweight_delete", "run_mutation"}
        if reads_receipts and calls & deletes:
            raise AssertionError(f"{name} deletes receipts without marking them")
    marking = inspect.getsource(ledger_steps._delete_receipts)
    assert "delete_scoped" in _calls(ledger_steps._delete_receipts)
    assert "removal_markers.mark_erased" in marking
    assert "mark_erased" in _calls(org_scope.delete_orgs)


class _Recorder:
    """Records each statement; the step's count finds `rows`, the ledger names the
    receipt stream's start (`start`) and two months hold `rows` of the scope's receipts
    each. A marker insert raises when `fail` is set, and writes `short` rows fewer than
    its month holds, as a retry whose first blocks were dropped as a cut attempt's would;
    `dedup` holds whether each was sent with a deduplication token."""

    def __init__(
        self, *, fail: bool = False, rows: int = 1, start: Any = APPLIED, short: int = 0
    ) -> None:
        self.fail, self.rows, self.start, self.short = fail, rows, start, short
        self.commands: list[str] = []
        self.reads: list[str] = []
        self.dedup: list[bool] = []

    async def execute(self, sql: str, params: Any = None, **kw: Any) -> int:
        marker = "audit_removal_markers" in sql
        if self.fail and marker:
            raise RuntimeError("insert failed")
        self.commands.append(" ".join(sql.split()))
        if not marker:
            return 0
        self.dedup.append(kw.get("dedup", True))
        return self.rows - self.short

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.reads.append(sql)
        if "loom._migrations" in sql:
            return {"applied_at": self.start}
        return {"n": self.rows}

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.reads.append(sql)
        if "toYYYYMM(ts) AS m" in sql:
            return [{"m": 202611, "n": self.rows}, {"m": 202612, "n": self.rows}]
        return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]


def _inserts(ch: _Recorder) -> list[str]:
    return [c for c in ch.commands if c.startswith("INSERT INTO loom.audit_removal_markers")]


def test_a_failed_marker_insert_stops_the_delete() -> None:
    ch = _Recorder(fail=True)
    with pytest.raises(RuntimeError):
        asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch))
    assert ch.commands == []


def test_an_unknown_stream_start_stops_the_delete() -> None:
    """With no ledger row for the chain's migration to place the markers by, no receipt is
    deleted: a NULL bound would mark none, and the delete would then run unmarked."""
    ch = _Recorder(start=None)
    with pytest.raises(removal_markers.ReceiptStreamUnknown):
        asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch))
    assert ch.commands == []


def test_a_marker_insert_short_of_its_month_stops_the_delete() -> None:
    """A month's insert that writes fewer markers than the month holds receipts, as a
    retry whose first blocks were dropped as a cut attempt's would, stops the step before
    the delete: none of the receipts left unmarked is removed."""
    ch = _Recorder(rows=3, short=1)
    with pytest.raises(removal_markers.MarkersShort):
        asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch))
    assert len(_inserts(ch)) == 1 and ch.commands == _inserts(ch)


def test_a_step_that_deletes_nothing_reads_no_receipt_to_mark() -> None:
    """The count comes first: a bounded re-verify of a completed erasure, which finds
    nothing, neither reads the ledger nor writes a marker."""
    ch = _Recorder(rows=0)
    assert asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch)) == 0
    assert ch.commands == [] and not [r for r in ch.reads if "_migrations" in r]


def test_the_markers_are_written_a_month_a_statement_before_the_delete() -> None:
    ch = _Recorder()
    asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch))
    first = ch.commands[:2]
    assert first == _inserts(ch)[:2] and len(_inserts(ch)) == 4  # two months, two tables
    assert all("toYYYYMM(ts) = {marker_month:UInt32}" in c for c in first)
    assert ch.commands[2].startswith("DELETE FROM loom.read_receipts ")
    # no token: a retry selects every receipt again, and no block of it is dropped
    assert ch.dedup == [False] * 4


def test_an_org_deletion_marks_its_receipts_with_its_own_predicate() -> None:
    ch = _Recorder()
    for table in (*chain.RECEIPT_TABLES, "loom.memory"):
        ch.commands.clear()
        asyncio.run(org_scope.delete_orgs(table, "MergeTree", ["acme"], wait_s=1, ch=ch))
        markers = _inserts(ch)
        if table not in chain.RECEIPT_TABLES:
            assert markers == []
            continue
        assert ch.commands[: len(markers)] == markers and len(markers) == 2
        assert f"FROM {table} WHERE (org IN {{orgs:Array(String)}} AND " in markers[0]


# ----------------------------------------------------------------------
# On clickhouse-local
# ----------------------------------------------------------------------


def _applied(path: Path, at: datetime) -> None:
    """The ledger row of the chain's migration, applied `at`."""
    clickhouse_local.run(
        [
            "INSERT INTO loom._migrations (filename, checksum, applied_at) "
            "SELECT {f:String}, {c:String}, {at:DateTime}"
        ],
        "SELECT 1",
        {"f": f"{chain.AUDIT_CHAIN_MIGRATION}_audit_chain_receipts.sql", "c": "0" * 64, "at": at},
        path=path,
    )


def _kept(path: Path, applied: datetime = APPLIED) -> KeptCH:
    ch = KeptCH(
        path,
        ddl("read_receipts"),
        ddl("read_receipts_private"),
        ddl("audit_removal_markers"),
        ddl("audit_checkpoints"),
        *migration("000_migrations.sql"),
    )
    _applied(path, applied)
    return ch


def _receipt(minutes: int, **kw: Any) -> dict[str, Any]:
    return {
        "ts": T0 + timedelta(minutes=minutes),
        "org": "acme",
        "namespace": "team",
        "kind": "memory",
        "item_key": f"k{minutes}",
        "operation": "memory.get",
        "actor": "alice@example.com",
        **kw,
    }


async def _markers(ch: KeptCH) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT stream, reason, record_ts, record_hash, erasure_id, drop_after "
        "FROM loom.audit_removal_markers ORDER BY record_ts"
    )


@needs_ch
@pytest.mark.asyncio
async def test_an_erasure_marks_what_it_deletes_and_the_recount_matches_the_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a marker outlives the longest retention, whatever the retention is now
    monkeypatch.setattr(settings, "retention_read_receipts_days", 120)
    keep = timedelta(days=receipt_retention_cap_days()) + chain.ERASED_KEEP_MARGIN
    ch = _kept(tmp_path)
    await ch.insert("loom.read_receipts", [_receipt(5), _receipt(40, namespace="other")])
    await ch.insert("loom.read_receipts_private", [_receipt(20)])
    # stamped before the receipt stream started: no seal holds it, so no marker either
    await ch.insert("loom.read_receipts", [_receipt(-45)])
    end = T0 + timedelta(hours=1)
    hashes = await ch.query_all(
        f"SELECT {chain.RECEIPT_HASH_SQL} AS h, ts FROM loom.read_receipts_private "
        f"UNION ALL SELECT {chain.RECEIPT_HASH_SQL} AS h, ts FROM loom.read_receipts "
        "WHERE namespace = 'team' AND ts >= {at:DateTime}",
        {"at": APPLIED},
    )
    sealed = await audit_markers.receipt_seal(T0, end, expected=0, ch=ch)
    assert (sealed.count, sealed.erased_seen) == (3, 0)

    deleted = await ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch)
    assert deleted == 3
    marks = await _markers(ch)
    assert sorted(m["record_hash"] for m in marks) == sorted(h["h"] for h in hashes)
    for m in marks:
        assert (m["stream"], m["reason"], m["erasure_id"]) == ("receipts", "erased", "")
        assert m["drop_after"] == m["record_ts"].replace(microsecond=0) + keep
    after = await audit_markers.receipt_seal(T0, end, expected=3, ch=ch)
    assert (after.count, after.digest, after.erased_seen) == (3, sealed.digest, 2)


@needs_ch
@pytest.mark.asyncio
async def test_a_person_erasure_marks_what_it_deletes_and_the_window_stays_verified(
    tmp_path: Path,
) -> None:
    """The person step deletes across the scope's namespaces and their mirrors with its
    namespace list and spellings; its markers carry the same predicate, so they name
    exactly the receipts it deletes, and the sealed window recounts as erased."""
    ch = _kept(tmp_path)
    mirror = "acl-0123456789abcdef01234567"
    person = {"person": "unmapped:U123", "actor": "svc:chat-bridge"}
    await ch.insert(
        "loom.read_receipts",
        [_receipt(5, **person), _receipt(6, person="unmapped:U999", actor="svc:chat-bridge")],
    )
    await ch.insert("loom.read_receipts_private", [_receipt(7, namespace=mirror, **person)])
    # another namespace of the org is outside the scope
    await ch.insert("loom.read_receipts", [_receipt(8, namespace="elsewhere", **person)])
    end = T0 + timedelta(hours=1)
    cp = svc.seal(T0, end, 0, "", "")
    obs = await audit_markers.receipt_seal(T0, end, expected=0, ch=ch)
    cp = replace(cp, receipt_count=obs.count, receipts_digest=obs.digest)
    assert obs.count == 4
    removed = await ch.query_all(
        f"SELECT {chain.RECEIPT_HASH_SQL} AS h FROM loom.read_receipts WHERE minute(ts) = 5 "
        f"UNION ALL SELECT {chain.RECEIPT_HASH_SQL} AS h FROM loom.read_receipts_private"
    )
    deleted = await ledger_steps.delete_speaker_receipts(
        "acme", ["team", mirror], ["unmapped:u123"], ch=ch
    )
    assert deleted == 2
    marks = await _markers(ch)
    assert sorted(m["record_hash"] for m in marks) == sorted(r["h"] for r in removed)
    many = await audit_markers.receipt_stats_many([cp], ch=ch)
    verdict = chain.classify_window(cp, (0, svc.EMPTY_DIGEST), many[T0], {}, "ok")
    assert (verdict.state, verdict.removals) == ("verified", frozenset({"erased"}))


@needs_ch
@pytest.mark.asyncio
async def test_a_readers_erasure_marks_only_their_receipts(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    await ch.insert("loom.read_receipts", [_receipt(5, user_id="u1"), _receipt(6, user_id="u2")])
    assert await ledger_steps.delete_read_receipts_by_user("acme", ["u1"], ch=ch) == 1
    marks = await _markers(ch)
    assert [m["record_ts"] for m in marks] == [T0 + timedelta(minutes=5)]


@needs_ch
@pytest.mark.asyncio
async def test_expired_markers_advance_once_a_window_and_never_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "retention_read_receipts_days", 90)
    monkeypatch.setattr(settings, "retention_audit_log_days", 0)  # kept: never covered
    ch = _kept(tmp_path)
    await ch.insert(
        "loom.audit_checkpoints",
        [
            {"window_start": T0 + timedelta(hours=i), "window_end": T0 + timedelta(hours=i + 1)}
            for i in range(4)
        ],
    )
    # retention cuts at now - 90 days, and coverage leads it by a day
    now = T0 + timedelta(days=89, hours=2, minutes=30)
    coverage = await audit_markers.expiry_coverage(ch=ch)
    assert coverage == {"audit": None, "receipts": None}
    two = T0 + timedelta(hours=2)
    assert await audit_markers.write_expired(now, H, coverage, ch=ch) == {"receipts": two}
    coverage = await audit_markers.expiry_coverage(ch=ch)
    assert coverage == {"audit": None, "receipts": two}
    # the same pass again writes nothing; a window later it advances by one
    assert await audit_markers.write_expired(now, H, coverage, ch=ch) == {}
    later = now + timedelta(minutes=40)
    three = T0 + timedelta(hours=3)
    assert await audit_markers.write_expired(later, H, coverage, ch=ch) == {"receipts": three}
    assert (await audit_markers.expiry_coverage(ch=ch))["receipts"] == three
    # an earlier clock never moves coverage back
    assert (
        await audit_markers.write_expired(
            now - timedelta(hours=3), H, await audit_markers.expiry_coverage(ch=ch), ch=ch
        )
        == {}
    )
    assert (await audit_markers.expiry_coverage(ch=ch))["receipts"] == three


@needs_ch
@pytest.mark.asyncio
async def test_the_stream_starts_at_the_migrations_apply_time(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    assert await audit_markers.receipts_from(ch=ch) == APPLIED
    # recorded twice: the later row, the one a merge of the ledger keeps
    _applied(tmp_path, APPLIED + timedelta(minutes=5))
    assert await audit_markers.receipts_from(ch=ch) == APPLIED + timedelta(minutes=5)
    empty = KeptCH(tmp_path / "empty", *migration("000_migrations.sql"))
    assert await audit_markers.receipts_from(ch=empty) is None


@needs_ch
@pytest.mark.asyncio
async def test_a_scope_over_months_is_marked_a_month_a_statement(tmp_path: Path) -> None:
    """Each month's markers are one insert, with its own deadline, and together they name
    every receipt the delete removes from the stream's start."""
    ch = _kept(tmp_path, applied=datetime(2026, 10, 1))
    sent: list[str] = []
    execute = ch.execute

    async def _execute(sql: str, params: Any = None, **kw: Any) -> int:
        sent.append(sql)
        return await execute(sql, params, **kw)

    ch.execute = _execute  # type: ignore[method-assign]
    await ch.insert(
        "loom.read_receipts",
        [_receipt(-60 * 24 * 20), _receipt(-60 * 24 * 40), _receipt(5), _receipt(6)],
    )
    hashes = await ch.query_all(f"SELECT {chain.RECEIPT_HASH_SQL} AS h FROM loom.read_receipts")
    assert await ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch) == 4
    assert len([s for s in sent if s.startswith("INSERT INTO loom.audit_removal_markers")]) == 3
    marks = await _markers(ch)
    assert sorted(m["record_hash"] for m in marks) == sorted(h["h"] for h in hashes)


@needs_ch
@pytest.mark.asyncio
async def test_an_org_deletion_marks_what_it_deletes_and_the_window_stays_verified(
    tmp_path: Path,
) -> None:
    ch = _kept(tmp_path)
    await ch.insert("loom.read_receipts", [_receipt(5, org="o2"), _receipt(6)])
    await ch.insert("loom.read_receipts_private", [_receipt(7, org="o2")])
    end = T0 + timedelta(hours=1)
    obs = await audit_markers.receipt_seal(T0, end, expected=0, ch=ch)
    cp = replace(svc.seal(T0, end, 0, "", ""), receipt_count=obs.count, receipts_digest=obs.digest)
    removed = await ch.query_all(
        f"SELECT {chain.RECEIPT_HASH_SQL} AS h FROM loom.read_receipts WHERE org = 'o2' "
        f"UNION ALL SELECT {chain.RECEIPT_HASH_SQL} AS h FROM loom.read_receipts_private"
    )
    for table in chain.RECEIPT_TABLES:
        await org_scope.delete_orgs(table, "MergeTree", ["o2"], wait_s=5, ch=ch)
    marks = await _markers(ch)
    assert sorted(m["record_hash"] for m in marks) == sorted(r["h"] for r in removed)
    assert {m["erasure_id"] for m in marks} == {""}  # the org-less table holds no org name
    left = await ch.query_all("SELECT org FROM loom.read_receipts")
    assert [r["org"] for r in left] == ["acme"]
    many = await audit_markers.receipt_stats_many([cp], ch=ch)
    verdict = chain.classify_window(cp, (0, svc.EMPTY_DIGEST), many[T0], {}, "ok")
    assert (verdict.state, verdict.removals) == ("verified", frozenset({"erased"}))


@needs_ch
@pytest.mark.asyncio
async def test_a_retention_drop_reads_as_expired_and_drops_the_erased_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verifier's expired marker covers a window a day before retention drops it, and
    the erased markers there go: once the receipts' parts are dropped, the recount reads
    fewer records as lawful, and no window outside coverage loses a marker."""
    monkeypatch.setattr(settings, "retention_read_receipts_days", 30)
    monkeypatch.setattr(settings, "retention_audit_log_days", 0)
    ch = _kept(tmp_path)
    await ch.insert(
        "loom.read_receipts",
        [
            _receipt(5, user_id="u1"),
            _receipt(6),
            _receipt(7),
            _receipt(65, user_id="u1"),
            _receipt(70),
        ],
    )
    cps = []
    for i in range(2):
        ws = T0 + timedelta(hours=i)
        obs = await audit_markers.receipt_seal(ws, ws + timedelta(hours=1), expected=0, ch=ch)
        cps.append(
            replace(
                svc.seal(ws, ws + timedelta(hours=1), 0, "", ""),
                receipt_count=obs.count,
                receipts_digest=obs.digest,
            )
        )
    await ch.insert(
        "loom.audit_checkpoints",
        [{"window_start": cp.window_start, "window_end": cp.window_end} for cp in cps],
    )
    # a reader's erasure in both windows: each marker stays until coverage reaches its window
    assert await ledger_steps.delete_read_receipts_by_user("acme", ["u1"], ch=ch) == 2
    now = T0 + timedelta(days=29, hours=1, minutes=30)  # covers the first window only
    coverage = await audit_markers.expiry_coverage(ch=ch)
    through = (await audit_markers.write_expired(now, H, coverage, ch=ch))["receipts"]
    assert through == T0 + timedelta(hours=1)
    assert await audit_markers.drop_covered_erased(through, ch=ch) == 1
    erased = [m["record_ts"] for m in await _markers(ch) if m["reason"] == "erased"]
    assert erased == [T0 + timedelta(minutes=65)]
    # retention drops the first window's receipts, forced here by a TTL at its end
    await ch.execute("ALTER TABLE loom.read_receipts MODIFY SETTING ttl_only_drop_parts = 0")
    await ch.execute(
        "ALTER TABLE loom.read_receipts MODIFY TTL "
        "if(ts < toDateTime('2026-12-01 11:00:00', 'UTC'), ts, toDateTime('2100-01-01', 'UTC'))"
    )
    await ch.execute("OPTIMIZE TABLE loom.read_receipts FINAL")
    assert [r["n"] for r in await ch.query_all("SELECT count() AS n FROM loom.read_receipts")] == [
        1
    ]
    coverage = await audit_markers.expiry_coverage(ch=ch)
    many = await audit_markers.receipt_stats_many(cps, ch=ch)
    first, second = (
        chain.classify_window(cp, (0, svc.EMPTY_DIGEST), many[cp.window_start], coverage, "ok")
        for cp in cps
    )
    assert (first.state, first.removals) == ("verified", frozenset({"expired"}))
    assert (second.state, second.removals) == ("verified", frozenset({"erased"}))
