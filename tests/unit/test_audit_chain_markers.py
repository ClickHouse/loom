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
    tables = (read_receipts.TABLE, read_receipts.PRIVATE_TABLE)
    assert audit_markers.RECEIPT_TABLES == tables
    assert ledger_steps.RECEIPT_TABLES == tables
    assert removal_markers.MARKERS == audit_markers.MARKERS == "loom.audit_removal_markers"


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
    assert {"mark_erased", "delete_scoped"} <= _calls(ledger_steps._delete_receipts)
    assert "mark_erased" in _calls(org_scope.delete_orgs)


class _Recorder:
    """Records each statement; a marker insert raises when `fail` is set."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.commands: list[str] = []

    async def execute(self, sql: str, params: Any = None, settings: Any = None) -> None:
        if self.fail and "audit_removal_markers" in sql:
            raise RuntimeError("insert failed")
        self.commands.append(" ".join(sql.split()))

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        return {"n": 1}

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> Any:
        return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]


def test_a_failed_marker_insert_stops_the_delete() -> None:
    ch = _Recorder(fail=True)
    with pytest.raises(RuntimeError):
        asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch))
    assert ch.commands == []


def test_an_org_deletion_marks_its_receipts_with_its_own_predicate() -> None:
    ch = _Recorder()
    for table in (*ledger_steps.RECEIPT_TABLES, "loom.memory"):
        ch.commands.clear()
        asyncio.run(org_scope.delete_orgs(table, "MergeTree", ["acme"], wait_s=1, ch=ch))
        markers = [c for c in ch.commands if c.startswith("INSERT INTO loom.audit_removal_markers")]
        if table not in ledger_steps.RECEIPT_TABLES:
            assert markers == []
            continue
        assert ch.commands.index(markers[0]) == 0 and len(markers) == 1
        assert f"FROM {table} WHERE (org IN {{orgs:Array(String)}} AND " in markers[0]


# ----------------------------------------------------------------------
# On clickhouse-local
# ----------------------------------------------------------------------


def _kept(path: Path) -> KeptCH:
    ch = KeptCH(
        path,
        ddl("read_receipts"),
        ddl("read_receipts_private"),
        ddl("audit_removal_markers"),
        ddl("audit_checkpoints"),
        *migration("000_migrations.sql"),
    )
    clickhouse_local.run(
        [
            "INSERT INTO loom._migrations (filename, checksum, applied_at) "
            "SELECT {f:String}, {c:String}, {at:DateTime}"
        ],
        "SELECT 1",
        {
            "f": f"{chain.AUDIT_CHAIN_MIGRATION}_audit_chain_receipts.sql",
            "c": "0" * 64,
            "at": APPLIED,
        },
        path=path,
    )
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
    assert await audit_markers.write_expired(now, H, coverage, ch=ch) == ["receipts"]
    coverage = await audit_markers.expiry_coverage(ch=ch)
    assert coverage == {"audit": None, "receipts": T0 + timedelta(hours=2)}
    # the same pass again writes nothing; a window later it advances by one
    assert await audit_markers.write_expired(now, H, coverage, ch=ch) == []
    later = now + timedelta(minutes=40)
    assert await audit_markers.write_expired(later, H, coverage, ch=ch) == ["receipts"]
    assert (await audit_markers.expiry_coverage(ch=ch))["receipts"] == T0 + timedelta(hours=3)
    # an earlier clock never moves coverage back
    assert (
        await audit_markers.write_expired(
            now - timedelta(hours=3), H, await audit_markers.expiry_coverage(ch=ch), ch=ch
        )
        == []
    )
    assert (await audit_markers.expiry_coverage(ch=ch))["receipts"] == T0 + timedelta(hours=3)


@needs_ch
@pytest.mark.asyncio
async def test_the_stream_starts_at_the_migrations_apply_time(tmp_path: Path) -> None:
    assert await audit_markers.receipts_from(ch=_kept(tmp_path)) == APPLIED
    empty = KeptCH(tmp_path / "empty", *migration("000_migrations.sql"))
    assert await audit_markers.receipts_from(ch=empty) is None
