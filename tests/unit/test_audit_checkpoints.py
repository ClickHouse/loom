"""Audit checkpoints: a chain over closed windows.

CH-free: the pure window, digest and link helpers, and the verifier's checkpoint
leg against a stub client that plays back a log.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.insights.domain import audit_checkpoints as svc
from server.observability import metrics
from server.workers import pass_context

H = 3600
T0 = datetime(2026, 9, 11, 10, 0, 0)

# ----------------------------------------------------------------------
# Pure helpers
# ----------------------------------------------------------------------


def test_floor_window_and_windows_to_seal_respect_grace_and_cap() -> None:
    assert svc.floor_window(datetime(2026, 9, 11, 10, 42, 7), H) == T0
    now = T0 + timedelta(hours=3, minutes=5)
    # No checkpoint yet: start at the first row's window; the window ending
    # at 13:00 is only 5 minutes old, inside the 10-minute grace, so it waits.
    wins = svc.windows_to_seal(
        None, T0 + timedelta(minutes=3), now, window_seconds=H, grace_seconds=600, max_windows=10
    )
    assert wins == [
        (T0, T0 + timedelta(hours=1)),
        (T0 + timedelta(hours=1), T0 + timedelta(hours=2)),
    ]
    # With a checkpoint, continue from its end; the cap bounds a pass.
    wins = svc.windows_to_seal(
        T0 + timedelta(hours=1),
        None,
        now + timedelta(hours=10),
        window_seconds=H,
        grace_seconds=600,
        max_windows=3,
    )
    assert len(wins) == 3 and wins[0][0] == T0 + timedelta(hours=1)
    # Empty log, no checkpoint: nothing to seal.
    assert (
        svc.windows_to_seal(None, None, now, window_seconds=H, grace_seconds=0, max_windows=5) == []
    )


def test_rows_digest_is_order_independent_and_matches_the_sql_shape() -> None:
    a, b = hashlib.sha256(b"a").hexdigest(), hashlib.sha256(b"b").hexdigest()
    assert svc.rows_digest([a, b]) == svc.rows_digest([b, a])
    assert svc.rows_digest([a + "\x00\x00", b]) == svc.rows_digest([a, b])  # FixedString padding
    assert svc.rows_digest([a, b]) == hashlib.sha256("".join(sorted([a, b])).encode()).hexdigest()
    assert svc.rows_digest([]) == svc.EMPTY_DIGEST
    sql = svc.rows_digest_sql()
    for piece in (
        "SHA256",
        "arrayStringConcat",
        "arraySort",
        "groupArray(toString(row_hash))",
        "lower(hex(",
    ):
        assert piece in sql, piece


def test_seal_chains_and_chain_breaks_detects_tampering_with_the_chain() -> None:
    c1 = svc.seal(T0, T0 + timedelta(hours=1), 3, "d1", "")
    c2 = svc.seal(T0 + timedelta(hours=1), T0 + timedelta(hours=2), 0, "", c1.checkpoint_hash)
    assert c2.rows_digest == svc.EMPTY_DIGEST and c2.prev_checkpoint_hash == c1.checkpoint_hash
    assert svc.chain_breaks([c1, c2]) == []
    # Rewriting a sealed count without re-hashing shows as a hash mismatch;
    # re-hashing it consistently breaks the link from its successor.
    forged = svc.Checkpoint(c1.window_start, c1.window_end, 2, "d1", "", c1.checkpoint_hash)
    assert [b["reason"] for b in svc.chain_breaks([forged, c2])] == ["checkpoint_hash mismatch"]
    rehashed = svc.seal(T0, T0 + timedelta(hours=1), 2, "d1", "")
    assert [b["reason"] for b in svc.chain_breaks([rehashed, c2])] == ["chain link mismatch"]


# ----------------------------------------------------------------------
# Verifier leg against a played-back log
# ----------------------------------------------------------------------


# The defaults ClickHouse reads back for the checkpoint columns a row was written without,
# as every row the previous build wrote is.
_ADDED_DEFAULTS = {
    "receipt_count": 0,
    "receipts_digest": "",
    "note": "",
    "key_id": "",
    "receipts_chain": "",
}


class _CH:
    """A log of (ts, row_hash) rows and a checkpoint table, answered in SQL shape. No live
    replica is listed, so the fleet reads as behind: the windows seal the audit rows
    alone, unsigned."""

    def __init__(self, rows: list[tuple[datetime, str]]) -> None:
        self.rows = list(rows)
        self.checkpoints: list[dict[str, Any]] = []
        self.markers: list[dict[str, Any]] = []
        self.executed: list[str] = []
        self.execute_fails = False
        self.marker_insert_fails = False

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        params = params or {}
        if "receipts_chain != ''" in sql:
            chained = [
                c
                for c in self.checkpoints
                if c.get("receipts_chain") and c["window_start"] < params["ws"]
            ]
            return max(chained, key=lambda c: c["window_start"], default=None)
        if "FROM loom.audit_removal_markers" in sql:
            assert "reason IN ('erased', 'revoked')" in sql, sql
            removed = [m for m in self.markers if m["reason"] in ("erased", "revoked")]
            return {"n": len([m for m in removed if m["record_ts"] < params["through"]])}
        if "min(ts)" in sql:
            return {"first_ts": min((t for t, _ in self.rows), default=None), "n": len(self.rows)}
        if "FROM loom.audit_log" in sql:
            ws, we = params["ws"], params["we"]
            hashes = [h for t, h in self.rows if ws <= t < we]
            return {"n": len(hashes), "digest": svc.rows_digest(hashes) if hashes else ""}
        if "uniqExact(window_start)" in sql:
            starts = {c["window_start"] for c in self.checkpoints}
            return {"n": len([w for w in starts if w < params["ws"]])}
        if "maxOrNullIf(window_end" in sql:
            ends = [c["window_end"] for c in self.checkpoints]
            return {
                s: max((e for e in ends if e <= cut), default=None) for s, cut in params.items()
            }
        raise AssertionError(sql)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any):
        params = params or {}
        if "FROM loom.instances" in sql or "FROM loom.audit_removal_markers" in sql:
            return []
        if "FROM loom.audit_log" in sql:
            # each window of a run: the first of `ends` after a row
            by_window: dict[int, list[str]] = {}
            for t, h in self.rows:
                if params["ws"] <= t < params["we"]:
                    w = next(i for i, end in enumerate(params["ends"], 1) if t < end)
                    by_window.setdefault(w, []).append(h)
            return [
                {"w": w, "n": len(hashes), "digest": svc.rows_digest(hashes)}
                for w, hashes in by_window.items()
            ]
        assert "FROM loom.audit_checkpoints" in sql
        rows = sorted(self.checkpoints, key=lambda r: r["window_start"], reverse=True)
        return [{**_ADDED_DEFAULTS, **r} for r in rows[: int(params.get("lim") or 10)]]

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> None:
        if self.execute_fails:
            raise TimeoutError()
        self.executed.append(sql)

    async def insert(self, table: str, rows: list[dict[str, Any]], settings=None):
        if table == "loom.audit_removal_markers":
            if self.marker_insert_fails:
                raise TimeoutError()
            self.markers.extend(rows)
            return
        assert table == "loom.audit_checkpoints"
        self.checkpoints.extend(rows)


def _hash(i: int) -> str:
    return hashlib.sha256(str(i).encode()).hexdigest()


def _epoch(ts: datetime) -> int:
    return int(ts.replace(tzinfo=UTC).timestamp())


def _cfg(**kw: Any):
    from server.insights.workers.audit_verifier import AuditVerifierConfig

    return AuditVerifierConfig(
        window_seconds=H, grace_seconds=600, verify_windows=24, max_seal_per_pass=48, **kw
    )


@pytest.mark.asyncio
async def test_first_pass_seals_closed_windows_and_second_pass_finds_them_intact() -> None:
    from server.insights.workers.audit_verifier import AuditVerifierResult, run_checkpoints

    rows = [(T0 + timedelta(minutes=m), _hash(m)) for m in (1, 30, 61, 62, 125)]
    ch = _CH(rows)
    now = T0 + timedelta(hours=3, minutes=20)
    r1 = AuditVerifierResult()
    await run_checkpoints(_cfg(), r1, ch=ch, now=now)
    assert (r1.windows_sealed, r1.windows_verified, r1.checkpoint_breaks) == (3, 0, [])
    assert r1.first_sealed == _epoch(T0)
    counts = [c["row_count"] for c in ch.checkpoints]
    assert counts == [2, 2, 1]
    assert ch.checkpoints[1]["prev_checkpoint_hash"] == ch.checkpoints[0]["checkpoint_hash"]
    r2 = AuditVerifierResult()
    await run_checkpoints(_cfg(), r2, ch=ch, now=now)
    assert (r2.windows_sealed, r2.windows_verified, r2.checkpoint_breaks) == (0, 3, [])
    assert r2.first_sealed is None
    # The first window of the pass, not of the chain.
    r3 = AuditVerifierResult()
    await run_checkpoints(_cfg(), r3, ch=ch, now=now + timedelta(hours=2))
    assert (r3.windows_sealed, r3.first_sealed) == (2, _epoch(T0 + timedelta(hours=3)))


@pytest.mark.asyncio
async def test_recount_reports_deletion_modification_and_late_insert() -> None:
    from server.insights.workers.audit_verifier import AuditVerifierResult, run_checkpoints

    rows = [(T0 + timedelta(minutes=m), _hash(m)) for m in (1, 30, 61, 62, 125, 130)]
    ch = _CH(rows)
    now = T0 + timedelta(hours=3, minutes=20)
    await run_checkpoints(_cfg(), AuditVerifierResult(), ch=ch, now=now)
    # Delete a row from window 0, alter a row's hash in window 1, add one to window 2.
    ch.rows = [r for r in ch.rows if r[0] != T0 + timedelta(minutes=30)]
    ch.rows = [(t, ("f" * 64 if t == T0 + timedelta(minutes=61) else h)) for t, h in ch.rows]
    ch.rows.append((T0 + timedelta(minutes=140), _hash(999)))
    res = AuditVerifierResult()
    await run_checkpoints(_cfg(), res, ch=ch, now=now)
    kinds = {b["window_start"]: b["kind"] for b in res.checkpoint_breaks}
    assert kinds == {
        T0.isoformat(): "deletion",
        (T0 + timedelta(hours=1)).isoformat(): "modification",
        (T0 + timedelta(hours=2)).isoformat(): "late_insert",
    }
    deletion = next(b for b in res.checkpoint_breaks if b["kind"] == "deletion")
    assert (deletion["sealed_count"], deletion["observed_count"]) == (2, 1)


@pytest.mark.asyncio
async def test_run_pass_emits_tamper_for_deletions_but_not_late_inserts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.insights.workers import audit_verifier as mod

    emitted: list[dict[str, Any]] = []

    async def _emit(event_type: str, **kw: Any) -> str:
        emitted.append({"event_type": event_type, **kw})
        return "h"

    async def _verify_page(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    async def _nothing(*_: Any, **__: Any) -> Any:
        return None

    async def _no_rows(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(mod.audit, "emit_strict", _emit)
    monkeypatch.setattr("server.settings.settings.storage_authority", "clickhouse")

    async def _reported(*_: Any, **__: Any) -> set[str]:
        return set()

    monkeypatch.setattr("server.insights.store.audit.verify_page", _verify_page)
    monkeypatch.setattr("server.insights.store.audit.latest_progress", _nothing)
    monkeypatch.setattr("server.insights.store.audit.system_rows_since", _no_rows)
    monkeypatch.setattr("server.insights.store.audit.reported_tamper_keys", _reported)
    calls: list[str] = []

    async def _fake_checkpoints(cfg, result, **_):
        calls.append("ran")
        result.checkpoint_breaks.append({"window_start": "w", "kind": "late_insert"})

    monkeypatch.setattr(mod, "run_checkpoints", _fake_checkpoints)
    out = await mod.run_pass(_cfg())
    assert calls == ["ran"] and out.checkpoint_breaks
    assert [e["event_type"] for e in emitted] == ["audit.verify_progress"]
    emitted.clear()

    async def _fake_deletion(cfg, result, **_):
        result.checkpoint_breaks.append({"window_start": "w", "kind": "deletion"})

    monkeypatch.setattr(mod, "run_checkpoints", _fake_deletion)
    await mod.run_pass(_cfg())
    assert emitted and emitted[0]["event_type"] == "audit.tamper_detected"
    assert emitted[0]["subject"]["checkpoint_break_count"] == 1


def test_settings_default_on_with_hourly_windows() -> None:
    from server.settings import settings

    assert settings.audit_checkpoint_window_seconds == 3600
    assert settings.audit_checkpoint_grace_seconds == 600


def test_a_receipt_stream_break_is_reported_apart_from_the_audit_streams() -> None:
    """An audit-stream break keeps the key earlier builds reported it under, so a
    rolling upgrade does not report it again; the receipt stream's is its own."""
    from server.insights.workers.audit_verifier import break_key

    w = T0.isoformat()
    audit = {"window_start": w, "kind": "deletion", "stream": "audit"}
    assert break_key(audit) == f"deletion:{w}" == break_key({"window_start": w, "kind": "deletion"})
    assert break_key({**audit, "stream": "receipts"}) == f"deletion:receipts:{w}"
    assert break_key({"window_start": w, "kind": "signature", "stream": ""}) == f"signature:{w}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "tamper"), [("signature", True), ("chain", True), ("late_insert", False)]
)
async def test_run_pass_reports_signature_and_chain_breaks_as_tamper_and_late_inserts_not(
    monkeypatch: pytest.MonkeyPatch, kind: str, tamper: bool
) -> None:
    from server.insights.workers import audit_verifier as mod

    emitted: list[str] = []

    async def _emit(event_type: str, **kw: Any) -> str:
        emitted.append(event_type)
        return "h"

    async def _none(*_: Any, **__: Any) -> Any:
        return None

    async def _empty(*_: Any, **__: Any) -> Any:
        return []

    async def _reported(*_: Any, **__: Any) -> set[str]:
        return set()

    async def _fake(cfg: Any, result: Any, **_: Any) -> None:
        result.checkpoint_breaks.append({"window_start": "w", "kind": kind, "stream": ""})

    monkeypatch.setattr(mod.audit, "emit_strict", _emit)
    monkeypatch.setattr("server.settings.settings.storage_authority", "clickhouse")
    monkeypatch.setattr("server.insights.store.audit.verify_page", _empty)
    monkeypatch.setattr("server.insights.store.audit.latest_progress", _none)
    monkeypatch.setattr("server.insights.store.audit.system_rows_since", _empty)
    monkeypatch.setattr("server.insights.store.audit.reported_tamper_keys", _reported)
    monkeypatch.setattr(mod, "run_checkpoints", _fake)
    await mod.run_pass(_cfg())
    assert ("audit.tamper_detected" in emitted) == tamper


def _ed25519() -> tuple[Any, bytes]:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    private = Ed25519PrivateKey.from_private_bytes(b"\x05" * 32)
    return private, private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


@pytest.mark.asyncio
async def test_once_the_fleet_is_upgraded_windows_seal_receipts_and_are_signed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import struct

    from server.auth import machines
    from server.core import audit_keys
    from server.insights.domain import audit_chain as chain
    from server.insights.store import audit_markers
    from server.insights.workers.audit_verifier import AuditVerifierResult, run_checkpoints

    private, public = _ed25519()
    obs = chain.ReceiptObs(2, "e" * 64)

    async def _true(*_: Any, **__: Any) -> bool:
        return True

    async def _from(**_: Any) -> datetime:
        return T0

    async def _seal(*_: Any, **__: Any) -> chain.ReceiptObs:
        return obs

    async def _many(windows: Any, **_: Any) -> dict[datetime, chain.ReceiptObs]:
        return {cp.window_start: obs for cp in windows}

    async def _active() -> Any:
        return audit_keys.AuditKey("kid1", public, T0, None)

    async def _sign(body: str, *, kids: Any = None) -> str:
        assert kids == ["kid1"]
        sig = struct.pack(">I", audit_keys.key_hash(public)) + private.sign(body.encode())
        return f"{body}\n— {audit_keys.KEY_NAME} {base64.b64encode(sig).decode()}\n"

    async def _public_keys() -> list[tuple[str, str]]:
        return [("kid1", audit_keys.vkey(public))]

    gauges: list[dict[str, int]] = []
    sealed: list[int] = []
    monkeypatch.setattr(machines, "fleet_at", _true)
    monkeypatch.setattr(audit_keys, "ready", _true)
    monkeypatch.setattr(audit_keys, "active", _active)
    monkeypatch.setattr(audit_keys, "sign_note", _sign)
    monkeypatch.setattr(audit_keys, "public_keys", _public_keys)
    monkeypatch.setattr(audit_markers, "receipts_from", _from)
    monkeypatch.setattr(audit_markers, "receipt_seal", _seal)
    monkeypatch.setattr(audit_markers, "receipt_stats_many", _many)
    monkeypatch.setattr(metrics, "record_audit_recount", lambda **kw: gauges.append(kw))
    monkeypatch.setattr(metrics, "record_receipts_sealed", sealed.append)
    rows = [(T0 + timedelta(minutes=m), _hash(m)) for m in (1, 61, 125)]
    ch = _CH(rows)
    now = T0 + timedelta(hours=3, minutes=20)
    first = AuditVerifierResult()
    await run_checkpoints(_cfg(), first, ch=ch, now=now)
    assert (first.windows_sealed, first.receipts_sealed) == (3, 6)
    assert sealed == [2, 2, 2]
    assert {(c["receipt_count"], c["receipts_digest"], c["key_id"]) for c in ch.checkpoints} == {
        (2, "e" * 64, "kid1")
    }
    assert all(c["note"].startswith(chain.NOTE_HEADER) for c in ch.checkpoints)
    again = AuditVerifierResult()
    await run_checkpoints(_cfg(), again, ch=ch, now=now)
    assert (again.windows_verified, again.windows_unsigned, again.checkpoint_breaks) == (3, 0, [])
    assert gauges == [
        {"windows_unsigned": 0, "notes_unchecked": 0},
        {"windows_unsigned": 0, "notes_unchecked": 0},
    ]
    # with the key history unreadable, the notes are counted unchecked, never breaks

    async def _unread() -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(audit_keys, "public_keys", _unread)
    unread = AuditVerifierResult()
    await run_checkpoints(_cfg(), unread, ch=ch, now=now)
    assert (unread.notes_unchecked, unread.checkpoint_breaks) == (3, [])
    assert gauges[-1] == {"windows_unsigned": 0, "notes_unchecked": 3}
    monkeypatch.setattr(audit_keys, "public_keys", _public_keys)
    # a note moved onto another window no longer verifies
    ch.checkpoints[1]["note"] = ch.checkpoints[0]["note"]
    moved = AuditVerifierResult()
    await run_checkpoints(_cfg(), moved, ch=ch, now=now)
    assert [b["kind"] for b in moved.checkpoint_breaks] == ["signature"]
    # a receipt seal blanked with its note breaks the receipt chain there, and blanked with
    # its receipt chain too, the next window's link, which the next note signs

    async def _breaks() -> list[tuple[str, str, str]]:
        res = AuditVerifierResult()
        await run_checkpoints(_cfg(), res, ch=ch, now=now)
        return [(b["kind"], b.get("stream", ""), b["window_start"]) for b in res.checkpoint_breaks]

    ch.checkpoints[1].update(note="", receipts_digest="")
    starts = [c["window_start"].isoformat() for c in ch.checkpoints]
    assert await _breaks() == [("chain", "receipts", starts[1])]
    ch.checkpoints[1]["receipts_chain"] = ""
    assert await _breaks() == [("chain", "receipts", starts[2])]
    # a window with no note is counted unsigned whatever else its recount finds
    assert gauges[-1] == {"windows_unsigned": 1, "notes_unchecked": 0}
    ch.checkpoints[0].update(note="", row_count=5)
    assert ("deletion", "audit", starts[0]) in await _breaks()
    assert gauges[-1] == {"windows_unsigned": 2, "notes_unchecked": 0}


@pytest.mark.asyncio
async def test_while_the_fleet_is_mixed_windows_seal_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import audit_keys
    from server.insights.workers.audit_verifier import AuditVerifierResult, run_checkpoints

    async def _never(*_: Any, **__: Any) -> Any:
        raise AssertionError("not asked while an older build serves")

    monkeypatch.setattr(audit_keys, "ready", _never)
    monkeypatch.setattr(audit_keys, "active", _never)
    ch = _CH([(T0 + timedelta(minutes=1), _hash(1))])
    res = AuditVerifierResult()
    await run_checkpoints(_cfg(), res, ch=ch, now=T0 + timedelta(hours=1, minutes=20))
    assert res.windows_sealed == 1 and res.receipts_sealed == 0
    assert (ch.checkpoints[0]["receipts_digest"], ch.checkpoints[0]["note"]) == ("", "")
    again = AuditVerifierResult()
    await run_checkpoints(_cfg(), again, ch=ch, now=T0 + timedelta(hours=1, minutes=20))
    assert (again.windows_verified, again.windows_unsigned, again.checkpoint_breaks) == (1, 1, [])
    # the previous build, holding the lease in turn, seals the next window with none of the
    # new fields: recounted with no break, and the receipt chain links past it
    start, end = T0 + timedelta(hours=1), T0 + timedelta(hours=2)
    older = svc.seal(start, end, 0, "", ch.checkpoints[0]["checkpoint_hash"])
    fields = ("row_count", "rows_digest", "prev_checkpoint_hash", "checkpoint_hash")
    ch.checkpoints.append(
        {"window_start": start, "window_end": end, **{f: getattr(older, f) for f in fields}}
    )
    later = T0 + timedelta(hours=3, minutes=20)
    mixed = AuditVerifierResult()
    await run_checkpoints(_cfg(), mixed, ch=ch, now=later)
    assert (mixed.windows_verified, mixed.windows_sealed, mixed.checkpoint_breaks) == (2, 1, [])
    last = AuditVerifierResult()
    await run_checkpoints(_cfg(), last, ch=ch, now=later)
    assert (last.windows_verified, last.checkpoint_breaks) == (3, [])


@pytest.mark.asyncio
async def test_a_failed_receipt_seal_seals_the_window_on_its_audit_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The receipt stream never stalls the audit chain: a window whose receipts cannot be
    read is sealed without them, counted, and the next is read by bucket, having no
    receipt seal before it to go by."""
    from server.auth import machines
    from server.core import audit_keys
    from server.insights.domain import audit_chain as chain
    from server.insights.store import audit_markers
    from server.insights.workers.audit_verifier import AuditVerifierResult, run_checkpoints

    asked: list[int | None] = []

    async def _true(*_: Any, **__: Any) -> bool:
        return True

    async def _false(*_: Any, **__: Any) -> bool:
        return False

    async def _from(**_: Any) -> datetime:
        return T0

    async def _seal(ws: datetime, we: datetime, *, expected: int | None, **_: Any) -> Any:
        asked.append(expected)
        if ws == T0 + timedelta(hours=1):
            raise TimeoutError()
        return chain.ReceiptObs(5, "e" * 64)

    monkeypatch.setattr(machines, "fleet_at", _true)
    monkeypatch.setattr(audit_keys, "ready", _false)
    monkeypatch.setattr(audit_markers, "receipts_from", _from)
    monkeypatch.setattr(audit_markers, "receipt_seal", _seal)
    ch = _CH([(T0 + timedelta(minutes=m), _hash(m)) for m in (1, 61, 125, 190)])
    res = AuditVerifierResult()
    with pass_context.ensure_pass("audit_verifier") as ctx:
        await run_checkpoints(_cfg(), res, ch=ch, now=T0 + timedelta(hours=4, minutes=20))
    assert (res.windows_sealed, res.receipt_seals_failed, res.receipts_sealed) == (4, 1, 15)
    assert [c["receipts_digest"] for c in ch.checkpoints] == ["e" * 64, "", "e" * 64, "e" * 64]
    assert [c["row_count"] for c in ch.checkpoints] == [1, 1, 1, 1]
    assert asked == [None, 5, None, 5]
    assert ctx.count == 1 and ctx.first() == ("receipt seal", "TimeoutError", "")


@pytest.mark.asyncio
async def test_receipts_count_as_sealed_once_their_checkpoint_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checkpoint insert that fails stops the leg, and the next pass seals its window
    again: its receipts are counted then, once."""
    from server.auth import machines
    from server.core import audit_keys
    from server.insights.domain import audit_chain as chain
    from server.insights.store import audit_markers
    from server.insights.workers.audit_verifier import AuditVerifierResult, run_checkpoints

    async def _true(*_: Any, **__: Any) -> bool:
        return True

    async def _false(*_: Any, **__: Any) -> bool:
        return False

    async def _from(**_: Any) -> datetime:
        return T0

    async def _seal(*_: Any, **__: Any) -> Any:
        return chain.ReceiptObs(5, "e" * 64)

    class _Fails(_CH):
        fail_at: datetime | None = T0 + timedelta(hours=1)

        async def insert(self, table: str, rows: list[dict[str, Any]], settings=None):
            if table == "loom.audit_checkpoints" and rows[0]["window_start"] == self.fail_at:
                raise TimeoutError()
            await super().insert(table, rows, settings)

    sealed: list[int] = []
    monkeypatch.setattr(machines, "fleet_at", _true)
    monkeypatch.setattr(audit_keys, "ready", _false)
    monkeypatch.setattr(audit_markers, "receipts_from", _from)
    monkeypatch.setattr(audit_markers, "receipt_seal", _seal)
    monkeypatch.setattr(metrics, "record_receipts_sealed", sealed.append)
    ch = _Fails([(T0 + timedelta(minutes=m), _hash(m)) for m in (1, 61)])
    now = T0 + timedelta(hours=2, minutes=20)
    failed = AuditVerifierResult()
    with pytest.raises(TimeoutError):
        await run_checkpoints(_cfg(), failed, ch=ch, now=now)
    assert (failed.windows_sealed, failed.receipts_sealed, sealed) == (1, 5, [5])
    ch.fail_at = None
    again = AuditVerifierResult()
    await run_checkpoints(_cfg(), again, ch=ch, now=now)
    assert (again.windows_sealed, again.receipts_sealed, sealed) == (1, 5, [5, 5])


@pytest.mark.asyncio
async def test_a_failed_receipt_recount_classifies_on_the_audit_rows_and_still_seals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A receipt recount that fails, a slow read of a merged month, never stalls the audit
    chain: the recounted windows are classified on their audit rows, the failure is
    logged and counted, and the windows closed since are sealed. A pass that reads only
    the newest runs counts the windows it left."""
    from server.auth import machines
    from server.core import audit_keys
    from server.insights.domain import audit_chain as chain
    from server.insights.store import audit_markers
    from server.insights.workers.audit_verifier import AuditVerifierResult, run_checkpoints

    async def _true(*_: Any, **__: Any) -> bool:
        return True

    async def _false(*_: Any, **__: Any) -> bool:
        return False

    async def _from(**_: Any) -> datetime:
        return T0

    async def _seal(*_: Any, **__: Any) -> chain.ReceiptObs:
        return chain.ReceiptObs(2, "e" * 64)

    async def _timeout(*_: Any, **__: Any) -> Any:
        raise TimeoutError()

    monkeypatch.setattr(machines, "fleet_at", _true)
    monkeypatch.setattr(audit_keys, "ready", _false)
    monkeypatch.setattr(audit_markers, "receipts_from", _from)
    monkeypatch.setattr(audit_markers, "receipt_seal", _seal)
    monkeypatch.setattr(audit_markers, "receipt_stats_many", _timeout)
    ch = _CH([(T0 + timedelta(minutes=m), _hash(m)) for m in (1, 61, 125, 190)])
    await run_checkpoints(
        _cfg(), AuditVerifierResult(), ch=ch, now=T0 + timedelta(hours=2, minutes=20)
    )
    assert len(ch.checkpoints) == 2
    res = AuditVerifierResult()
    with pass_context.ensure_pass("audit_verifier") as ctx:
        await run_checkpoints(_cfg(), res, ch=ch, now=T0 + timedelta(hours=4, minutes=20))
    assert (res.windows_verified, res.checkpoint_breaks) == (2, [])
    assert (res.receipt_recounts_failed, res.receipt_recounts_skipped) == (2, 0)
    assert res.windows_sealed == 2 and len(ch.checkpoints) == 4
    assert ctx.count == 1 and ctx.first() == ("receipt recount", "TimeoutError", "")

    async def _newest(windows: Any, *, max_runs: int, **_: Any) -> Any:
        assert max_runs == chain.RECOUNT_MAX_RUNS
        return {windows[-1].window_start: chain.ReceiptObs(2, "e" * 64)}

    monkeypatch.setattr(audit_markers, "receipt_stats_many", _newest)
    bounded = AuditVerifierResult()
    await run_checkpoints(_cfg(), bounded, ch=ch, now=T0 + timedelta(hours=4, minutes=20))
    assert (bounded.receipt_recounts_failed, bounded.receipt_recounts_skipped) == (0, 3)
    assert bounded.checkpoint_breaks == []


@pytest.mark.asyncio
async def test_an_advance_of_the_receipt_coverage_drops_the_covered_removal_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the receipt stream's expiry coverage advances, the pass deletes the removed
    receipts' markers, `erased` and `revoked`, of the windows it now reaches, in one
    lightweight delete. A delete that fails is a failure of the pass, and the leg still
    completes."""
    from server.insights.workers.audit_verifier import AuditVerifierResult, run_checkpoints

    monkeypatch.setattr("server.settings.settings.retention_read_receipts_days", 90)
    monkeypatch.setattr("server.settings.settings.retention_audit_log_days", 0)
    rows = [(T0 + timedelta(minutes=m), _hash(m)) for m in (1, 61)]
    erased = {"stream": "receipts", "reason": "erased", "record_ts": T0 + timedelta(minutes=5)}
    revoked = {**erased, "reason": "revoked"}
    # retention cuts at now - 90 days, and coverage leads it by a day: through 12:00
    now = T0 + timedelta(days=89, hours=2, minutes=20)
    ch = _CH(rows)
    ch.markers.extend([erased, revoked])
    res = AuditVerifierResult()
    with pass_context.ensure_pass("audit_verifier") as ctx:
        await run_checkpoints(_cfg(), res, ch=ch, now=now)
    assert [m["record_ts"] for m in ch.markers if m["reason"] == "expired"] == [
        T0 + timedelta(hours=2)
    ]
    [delete] = ch.executed
    assert delete.startswith("DELETE FROM loom.audit_removal_markers WHERE")
    assert "reason IN ('erased', 'revoked')" in delete
    assert delete.endswith("SETTINGS lightweight_deletes_sync = 0") and ctx.count == 0
    failed = _CH(rows)
    failed.markers.append(erased)
    failed.execute_fails = True
    res = AuditVerifierResult()
    with pass_context.ensure_pass("audit_verifier") as ctx:
        await run_checkpoints(_cfg(), res, ch=failed, now=now)
    assert res.windows_sealed == 48 and len(failed.checkpoints) == 48
    assert ctx.count == 1 and ctx.first() == ("removal marker drop", "TimeoutError", "")


@pytest.mark.asyncio
async def test_a_failed_expiry_marker_write_still_returns_the_recount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An expired marker insert that fails is a failure of the pass and drops no removed
    receipt's marker, and the leg still returns, its recounts with it, so the pass merges them into
    the row check's queue."""
    from server.insights.workers.audit_verifier import AuditVerifierResult, run_checkpoints

    monkeypatch.setattr("server.settings.settings.retention_read_receipts_days", 90)
    monkeypatch.setattr("server.settings.settings.retention_audit_log_days", 0)
    now = T0 + timedelta(days=89, hours=2, minutes=20)
    ch = _CH([(T0 + timedelta(minutes=m), _hash(m)) for m in (1, 61)])
    ch.markers.append(
        {"stream": "receipts", "reason": "erased", "record_ts": T0 + timedelta(minutes=5)}
    )
    ch.marker_insert_fails = True
    for _ in range(2):
        res = AuditVerifierResult()
        with pass_context.ensure_pass("audit_verifier") as ctx:
            await run_checkpoints(_cfg(), res, ch=ch, now=now)
        assert ctx.count == 1 and ctx.first() == ("expiry marker write", "TimeoutError", "")
    assert len(res.recounts) == 24 and res.checkpoint_breaks == []
    assert ch.executed == [] and [m["reason"] for m in ch.markers] == ["erased"]


@pytest.mark.asyncio
async def test_a_pass_that_skips_the_checkpoint_leg_leaves_the_chain_gauges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gauges describe the last recount: a catch-up pass between two checkpoint legs
    sets none of them."""
    import json

    from server.insights.domain import audit_verify as verify
    from server.insights.workers import audit_verifier as mod

    now = 100 * H
    progress = json.dumps(verify.encode(verify.Progress(through=now - H, checkpoints_at=now - 60)))

    async def _progress(*_: Any, **__: Any) -> str:
        return progress

    async def _none(*_: Any, **__: Any) -> list[Any]:
        return []

    async def _emit(*_: Any, **__: Any) -> str:
        return "h"

    async def _leg(*_: Any, **__: Any) -> None:
        raise AssertionError("the checkpoint leg ran")

    recorded: list[Any] = []
    monkeypatch.setattr("server.settings.settings.storage_authority", "clickhouse")
    monkeypatch.setattr("server.insights.store.audit.latest_progress", _progress)
    monkeypatch.setattr("server.insights.store.audit.system_rows_since", _none)
    monkeypatch.setattr("server.insights.store.audit.verify_page", _none)
    monkeypatch.setattr(mod.audit, "emit_strict", _emit)
    monkeypatch.setattr(mod, "run_checkpoints", _leg)
    monkeypatch.setattr(metrics, "record_audit_recount", lambda **kw: recorded.append(kw))
    with pass_context.ensure_pass("audit_verifier") as ctx:
        res = await mod.run_pass(_cfg(), now=now)
    assert res.saved and ctx.count == 0 and recorded == []
