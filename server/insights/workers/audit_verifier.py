"""Audit tamper-detection worker.

Recomputes `row_hash` for every `loom.audit_log` row once its window has closed and
compares it against the stored hash (per-row tamper evidence, not a hash chain).
Mismatches are emitted as an `audit.tamper_detected` row, so a verifier alarm itself
lands in the audit trail being verified. Each break is reported once: the row lists
the keys of the breaks it reports (`break_keys`), and a later pass leaves out a key an
earlier row named.

The walk goes through closed windows oldest first, a span of contiguous windows at a
time in sort-key order, under a durable watermark (`audit.verify_progress`, the rules in
insights/domain/audit_verify.py). A window is closed once it ended `grace` ago, and,
under the Postgres authority, before the oldest audit row Postgres still owes
ClickHouse. Every read runs with sequential consistency, so a replica that has not
fetched an acknowledged part answers none of them. A pass verifies at most
`audit_verify_max_rows_per_pass` rows; one that leaves closed windows unverified runs
again after `audit_verifier_behind_interval_seconds`.

Second leg: checkpoints over closed windows. It seals windows whose end is past the
grace period — row count plus an order-independent digest of their row hashes, chained
to the previous checkpoint, the window's read receipts as a count and digest, and a
signed note (insights/domain/audit_chain.py) — and recounts the most recent sealed
windows. A recount that comes up short is a deletion, which no per-row hash can show,
unless removal markers make it lawful; one above the rows the walk verified in that
window queues it to be verified again.

With a governance journal store configured, the checkpoint leg then hands the governance
outbox one `audit.checkpoint` record per sealed checkpoint it has not handed yet, oldest
first, from the oldest the first time or after a restore rewound the table
(`journal_checkpoints`), so the journal holds every checkpoint and signature the table
holds.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Sequence
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from server.core import governance_journal, pg
from server.core.ch import sequential_reads
from server.core.hashing import hash_text, sha256_text
from server.insights.domain import audit_verify as verify
from server.observability import audit, metrics
from server.observability.audit import row_matches_hash
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

if TYPE_CHECKING:
    from server.insights.domain.audit_chain import ReceiptObs
    from server.insights.domain.audit_checkpoints import Checkpoint

log = logging.getLogger(__name__)

# Rows read per page of a span walk.
VERIFY_PAGE_ROWS = 10_000
# Row breaks one pass reports: the walk stops at the row of the last one, so a break
# past it is found and reported by the next pass.
MAX_BREAK_KEYS = 1000
# not a setting: the checkpoint records one pass hands the governance outbox; the first walk
# after a store is configured takes one checkpoint leg per 1,000 windows sealed before it
JOURNAL_PER_PASS = 1000
# The actor of the worker's own rows, and of its checkpoint records.
ACTOR = "audit-verifier-worker"


@dataclass(frozen=True)
class AuditVerifierConfig:
    window_seconds: int = 3600
    grace_seconds: int = 600
    verify_windows: int = 24
    max_seal_per_pass: int = 48
    span_windows: int = 24
    # How often the checkpoint leg runs; a catch-up pass between does not repeat it.
    checkpoint_interval_seconds: int = 3600


@dataclass
class AuditVerifierResult:
    rows_checked: int = 0
    breaks: list[dict[str, Any]] = field(default_factory=list)
    windows_sealed: int = 0
    windows_verified: int = 0
    # Windows the walk finished this pass.
    windows_closed: int = 0
    # Closed windows are left for the next pass.
    behind: bool = False
    # Seconds from the oldest window still to verify to now, and the windows queued
    # for a re-scan, as the progress row this pass wrote says.
    lag_seconds: int = 0
    pending_windows: int = 0
    # The progress row was written.
    saved: bool = False
    # Breaks this pass found that no earlier tamper row reported.
    new_breaks: int = 0
    # Checkpoint findings: {"window_start", "kind", ...}, with "stream" naming the audit
    # rows or the read receipts. 'deletion', 'modification', 'chain' and 'signature' are
    # tamper evidence; 'late_insert' is reported but is not by itself tampering (a
    # backfill or a very late async insert).
    checkpoint_breaks: list[dict[str, Any]] = field(default_factory=list)
    # The rows the checkpoint leg counted in each sealed window it recounted, by start.
    recounts: dict[int, int] = field(default_factory=dict)
    # Recounted windows with no signed note, signed notes left unchecked because the
    # audit key's history could not be read, the read receipts sealed this pass, and the
    # windows sealed without their receipts because reading them failed.
    windows_unsigned: int = 0
    notes_unchecked: int = 0
    receipts_sealed: int = 0
    receipt_seals_failed: int = 0
    # Receipt-sealed windows recounted on their audit rows alone: their receipts could not
    # be read, or lay past the runs one pass recounts (`RECOUNT_MAX_RUNS`).
    receipt_recounts_failed: int = 0
    receipt_recounts_skipped: int = 0
    # Start of the oldest window the walk verified rows of.
    oldest_verified: int | None = None
    # Start of the first window this pass sealed, and the checkpoint records the
    # governance outbox took.
    first_sealed: int | None = None
    checkpoints_journalled: int = 0


def _config_from_settings() -> AuditVerifierConfig:
    return AuditVerifierConfig(
        window_seconds=int(settings.audit_checkpoint_window_seconds),
        grace_seconds=int(settings.audit_checkpoint_grace_seconds),
        verify_windows=int(settings.audit_checkpoint_verify_windows),
        max_seal_per_pass=int(settings.audit_checkpoint_max_seal_per_pass),
        span_windows=int(settings.audit_verify_span_windows),
        checkpoint_interval_seconds=int(settings.audit_verifier_interval_seconds),
    )


async def run_checkpoints(
    cfg: AuditVerifierConfig, result: AuditVerifierResult, *, ch: Any = None, now: Any = None
) -> None:
    """Recount the recent sealed windows, then seal the windows closed since. Fail-open:
    a checkpoint error never blocks the per-row leg (logged, counted).

    Once every live process runs the chain's migration, no build that deletes receipts
    without marking them is left: a window from the receipt stream's start then seals its
    receipts too, and, with the audit key loaded, carries a signed note. Every window
    chains its receipt seal (`receipts_chain`), which the note signs. The receipt stream
    never stalls the audit chain: a window whose receipts cannot be read is sealed on its
    audit rows alone, and a failed receipt recount leaves the recounted windows classified
    on theirs. A pass recounts the receipts of the newest `RECOUNT_MAX_RUNS` runs of
    windows. Each pass also advances the expiry coverage of both streams
    (`audit_markers.write_expired`) and drops the removed receipts' markers the receipt
    stream's coverage has reached; either failing is a failure of the pass, after the
    recount and the seal it leaves in place. The chain's gauges are set from the recount this leg
    made, and stand between the passes that skip it."""
    from server.auth import machines
    from server.core import audit_keys
    from server.core.ch import get_client
    from server.insights.app import audit_chain as chain_app
    from server.insights.domain import audit_chain as chain_mod
    from server.insights.domain import audit_checkpoints as svc
    from server.insights.store import audit as audit_repo
    from server.insights.store import audit_markers

    now = (now or datetime.now(UTC)).replace(tzinfo=None)
    kw = {"ch": ch} if ch is not None else {}
    fleet = await machines.fleet_at(ch or get_client(), chain_mod.AUDIT_CHAIN_MIGRATION)
    signing = fleet and await audit_keys.ready()
    receipts_from = await _receipts_from(**kw) if fleet else None
    chain = await audit_repo.latest_checkpoints(max(cfg.verify_windows, 1), **kw)
    coverage = await audit_markers.expiry_coverage(**kw)
    keys = await chain_app.public_keys() if any(cp.note for cp in chain) else {}
    # --- verify what is already sealed -----------------------------------
    for brk in svc.chain_breaks(chain):
        result.checkpoint_breaks.append({**brk, "kind": "chain"})
    before = await audit_repo.receipts_chain_before(chain[0].window_start, **kw) if chain else ""
    for cp, holds in zip(chain, chain_mod.receipt_links(chain, before), strict=True):
        if not holds:
            start = cp.window_start.isoformat()
            result.checkpoint_breaks.append(
                {"window_start": start, "kind": "chain", "stream": "receipts"}
            )
    first = await audit_repo.chain_position(chain[0].window_start, **kw) if chain else 1
    recounted_receipts = await _recount_receipts(chain, result, **kw)
    recounted = await chain_app.recount(chain, first, keys, coverage, recounted_receipts, **kw)
    for r in recounted:
        result.windows_verified += 1
        result.recounts[chain_mod.epoch(r.cp.window_start)] = r.audit_count
        result.windows_unsigned += r.signature == "none"
        result.notes_unchecked += r.signature == "unchecked"
        result.checkpoint_breaks.extend(r.verdict.breaks)
    metrics.record_audit_recount(
        windows_unsigned=result.windows_unsigned, notes_unchecked=result.notes_unchecked
    )
    # --- seal what has closed since ---------------------------------------
    await _seal_closed(
        cfg,
        result,
        chain,
        seq=recounted[-1].seq + 1 if recounted else 1,
        tip=chain_mod.receipts_chain_tip(chain, before),
        signing=signing,
        receipts_from=receipts_from,
        now=now,
        **kw,
    )
    try:
        expired = await audit_markers.write_expired(now, cfg.window_seconds, coverage, **kw)
    except Exception as e:  # noqa: BLE001 — the next pass advances the coverage; the recount stands
        log.warning("audit chain: the expiry coverage was not advanced: %s", type(e).__name__)
        pass_context.note_failure(e, "expiry marker write")
        return
    if "receipts" in expired:
        try:
            await audit_markers.drop_covered_removed(expired["receipts"], **kw)
        except Exception as e:  # noqa: BLE001 — the next advance drops them, their TTL at last
            log.warning(
                "audit chain: the covered removal markers were not dropped: %s", type(e).__name__
            )
            pass_context.note_failure(e, "removal marker drop")


async def _seal_closed(
    cfg: AuditVerifierConfig,
    result: AuditVerifierResult,
    chain: Sequence[Checkpoint],
    *,
    seq: int,
    tip: str,
    signing: bool,
    receipts_from: datetime | None,
    now: datetime,
    ch: Any = None,
) -> None:
    """Seal the windows closed since the newest checkpoint of `chain` (from the earliest
    audit row when there is none), at chain positions from `seq`, each chaining its
    receipt seal after `tip` and the windows sealed before it. A window from
    `receipts_from` seals its receipts too, or its audit rows alone when they cannot be
    read; with `signing`, each carries a signed note."""
    from server.insights.app import audit_chain as chain_app
    from server.insights.domain import audit_chain as chain_mod
    from server.insights.domain import audit_checkpoints as svc
    from server.insights.store import audit as audit_repo
    from server.insights.store import audit_markers

    kw = {"ch": ch} if ch is not None else {}
    last_end = chain[-1].window_end if chain else None
    prev_hash = chain[-1].checkpoint_hash if chain else ""
    # The newest receipt seal, which tells how to read the next window (`seal_bucketed`).
    expected = chain[-1].receipt_count if chain and chain[-1].receipts_digest else None
    first_ts = None if chain else await audit_repo.earliest_audit_ts(**kw)
    for ws, we in svc.windows_to_seal(
        last_end,
        first_ts,
        now,
        window_seconds=cfg.window_seconds,
        grace_seconds=cfg.grace_seconds,
        max_windows=cfg.max_seal_per_pass,
    ):
        n, digest = await audit_repo.window_stats(ws, we, **kw)
        cp = svc.seal(ws, we, n, digest, prev_hash)
        sealed = 0  # counted once the checkpoint is stored: a failed insert seals it again
        if receipts_from is not None and ws >= receipts_from:
            try:
                receipts = await audit_markers.receipt_seal(ws, we, expected=expected, **kw)
            except Exception as e:  # noqa: BLE001 — a receipt read never stalls the audit chain
                log.warning(
                    "audit chain: window %s sealed without its receipts: %s",
                    ws.isoformat(),
                    type(e).__name__,
                )
                pass_context.note_failure(e, "receipt seal")
                result.receipt_seals_failed += 1
            else:
                cp = replace(cp, receipt_count=receipts.count, receipts_digest=receipts.digest)
                sealed = receipts.count
        expected = cp.receipt_count if cp.receipts_digest else None
        cp = replace(cp, receipts_chain=chain_mod.receipts_chain(tip, cp))
        tip = cp.receipts_chain
        if signing:
            cp = await chain_app.sign(cp, seq)
        await audit_repo.insert_checkpoint(
            {
                "window_start": cp.window_start,
                "window_end": cp.window_end,
                "row_count": cp.row_count,
                "rows_digest": cp.rows_digest,
                "prev_checkpoint_hash": cp.prev_checkpoint_hash,
                "checkpoint_hash": cp.checkpoint_hash,
                "receipt_count": cp.receipt_count,
                "receipts_digest": cp.receipts_digest,
                "note": cp.note,
                "key_id": cp.key_id,
                "receipts_chain": cp.receipts_chain,
                "created_at": now,
            },
            **kw,
        )
        prev_hash, seq = cp.checkpoint_hash, seq + 1
        if result.first_sealed is None:
            result.first_sealed = chain_mod.epoch(ws)
        result.windows_sealed += 1
        result.receipts_sealed += sealed
        metrics.record_receipts_sealed(sealed)


async def _receipts_from(*, ch: Any = None) -> datetime | None:
    """When the receipt stream starts; None when the migration ledger cannot be read, so
    the pass seals no receipts rather than a window it cannot place."""
    from server.insights.store import audit_markers

    try:
        return await audit_markers.receipts_from(ch=ch)
    except Exception as e:  # noqa: BLE001 — an unread ledger seals no receipts this pass
        log.warning("audit chain: the migration ledger read failed: %s", type(e).__name__)
        return None


async def _recount_receipts(
    checkpoints: Sequence[Checkpoint], result: AuditVerifierResult, *, ch: Any = None
) -> dict[datetime, ReceiptObs]:
    """The receipt stream of the newest `RECOUNT_MAX_RUNS` runs of the receipt-sealed
    windows of `checkpoints`; none when the read fails, which is logged and counted, so the
    windows are classified on their audit rows and the pass goes on to seal."""
    from server.insights.domain import audit_chain as chain_mod
    from server.insights.store import audit_markers

    sealed = [cp for cp in checkpoints if cp.receipts_digest]
    if not sealed:
        return {}
    kw = {"ch": ch} if ch is not None else {}
    try:
        found = await audit_markers.receipt_stats_many(
            sealed, max_runs=chain_mod.RECOUNT_MAX_RUNS, **kw
        )
    except Exception as e:  # noqa: BLE001 — a receipt read never stalls the audit chain
        log.warning("audit chain: the receipt recount failed: %s", type(e).__name__)
        pass_context.note_failure(e, "receipt recount")
        result.receipt_recounts_failed += len(sealed)
        return {}
    result.receipt_recounts_skipped += len(sealed) - len(found)
    return found


def checkpoint_change(cp: Checkpoint) -> governance_journal.Change:
    """The `audit.checkpoint` record of a sealed checkpoint: its row as sealed, times as
    epoch seconds. Its id is its window's and its body's digest, so a window handed again
    (a pass that stopped before its progress row, an older build's progress row that drops
    the field) is the same record, and a window sealed again with any other contents, its
    note or receipts alone included, is another."""
    from server.insights.domain.audit_chain import epoch

    start = epoch(cp.window_start)
    body = {
        "window_start": start,
        "window_end": epoch(cp.window_end),
        "row_count": cp.row_count,
        "rows_digest": cp.rows_digest,
        "prev_checkpoint_hash": cp.prev_checkpoint_hash,
        "checkpoint_hash": cp.checkpoint_hash,
        "receipt_count": cp.receipt_count,
        "receipts_digest": cp.receipts_digest,
        "note": cp.note,
        "key_id": cp.key_id,
        "receipts_chain": cp.receipts_chain,
    }
    return governance_journal.evidence_change(
        "audit.checkpoint",
        f"{start}:{sha256_text(governance_journal.canonical(body))}",
        filed_on="deployment",
        body=body,
        actor=ACTOR,
    )


def _naive(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, UTC).replace(tzinfo=None)


async def journal_checkpoints(p: verify.Progress) -> int:
    """Hand the governance outbox a record of each sealed checkpoint of a window after the
    one `p` last handed (`journalled_through`; None: every one), oldest first, up to
    JOURNAL_PER_PASS, and move `p` to the last one handed. Returns how many were. The
    checkpoint rows are inserted first, so a stop between the two is repaired by the next
    pass, which hands them again. A failed outbox write raises
    GovernanceOutboxUnavailable, and `p` does not move."""
    from server.insights.domain.audit_chain import epoch
    from server.insights.store import audit as audit_repo

    after = p.journalled_through
    start = _naive(0 if after is None else after + 1)
    sealed = await audit_repo.checkpoints_between(start, None, limit=JOURNAL_PER_PASS)
    last = sealed[-1].window_start if sealed else None
    if len(sealed) == JOURNAL_PER_PASS and sealed[0].window_start != last:
        # A full page may stop inside its last window, one sealed twice: that window
        # waits for the next pass, which reads all of it.
        sealed = [cp for cp in sealed if cp.window_start != last]
    if not sealed:
        return 0
    changes = [checkpoint_change(cp) for cp in sealed]
    await governance_journal.record(changes)
    p.journalled_through = epoch(sealed[-1].window_start)
    p.journalled_record = changes[-1].record_id
    return len(changes)


async def _rewound(p: verify.Progress, first_sealed: int | None) -> bool:
    """Whether a restore rewound the checkpoint table behind `p`'s cursor, so a window
    sealed again since may be one the cursor passed: this leg sealed a window at or
    before it, or the table no longer holds the checkpoint last handed. The table is
    read, not this leg's seals alone, since a leg that sealed again and then failed to
    write its progress row leaves the cursor where it was."""
    from server.insights.store import audit as audit_repo

    at = p.journalled_through
    if at is None:
        return False
    if first_sealed is not None and first_sealed <= at:
        return True
    held = await audit_repo.checkpoints_between(_naive(at), _naive(at + 1))
    return p.journalled_record not in {checkpoint_change(cp).record_id for cp in held}


async def _journal(p: verify.Progress, result: AuditVerifierResult) -> None:
    """The checkpoint leg's journal step: with no journal store, the cursor is cleared, so
    a store configured later walks from the oldest checkpoint, as does a leg that finds
    the table rewound (`_rewound`); a record handed again keeps its id. A failed step is
    logged and noted, and the next leg hands the same records again."""
    if governance_journal.store() is None:
        p.journalled_through = p.journalled_record = None
        return
    try:
        if await _rewound(p, result.first_sealed):
            p.journalled_through = p.journalled_record = None
        result.checkpoints_journalled = await journal_checkpoints(p)
    except Exception as e:  # noqa: BLE001 — the windows stay sealed and signed in ClickHouse
        log.warning("audit verifier: checkpoint records not handed to the outbox: %s", e)
        pass_context.note_failure(e, "checkpoint journal")


def break_key(b: dict[str, Any]) -> str:
    """A break's identity: a row break by the row (its ts, request_id and
    the stored hash, which a second edit changes), a checkpoint break by its
    kind and window, and the receipt stream's by its stream too."""
    if "kind" in b:
        stream = "receipts:" if b.get("stream") == "receipts" else ""
        return f"{b['kind']}:{stream}{b.get('window_start', '')}"
    return f"row:{b['ts']}:{b['request_id']}:{b.get('row_hash', '')}"


def _check_page(
    page: list[dict[str, Any]], window_seconds: int, room: int
) -> tuple[list[dict[str, Any]], dict[int, int], int]:
    """The breaks of one page, its rows per window and how many rows it checked: it stops
    after the row of the `room`th break and the rows identical to it, so the walk can
    resume after that row. CPU-bound: run off the loop."""
    from server.insights.domain.audit_chain import epoch
    from server.insights.store.audit import row_key

    breaks: list[dict[str, Any]] = []
    per_window: dict[int, int] = {}
    used = 0
    last = None  # the key of the `room`th break's row, once it is found
    for r in page:
        if last is not None and row_key(r) != last:
            break
        used += 1
        secs = epoch(r["ts"])
        start = secs - secs % window_seconds
        per_window[start] = per_window.get(start, 0) + 1
        if last is not None or row_matches_hash(r):
            continue
        breaks.append(
            {
                "partition": int(r["partition"]),
                "org": str(r["org"]),
                "ts": r["ts"].isoformat(),
                "request_id": r["request_id"],
                "row_hash": hash_text(r.get("row_hash")),
                "reason": "row_hash mismatch",
            }
        )
        if len(breaks) >= room:
            last = row_key(r)
    return breaks, per_window, used


async def _walk(
    cfg: AuditVerifierConfig,
    p: verify.Progress,
    closed_end: int,
    result: AuditVerifierResult,
    stop_at: float,
) -> None:
    """Walk spans of closed windows from `p` until none is left, the row budget is
    spent or `stop_at` (monotonic) passed; `p` keeps where the walk stopped."""
    from server.insights.store import audit as audit_repo

    budget = settings.audit_verify_max_rows_per_pass

    def rows() -> int:
        """The rows the next page may read: none once the budget is spent or `stop_at`
        passed."""
        if result.rows_checked >= budget or time.monotonic() >= stop_at:
            return 0
        pass_context.check_stop()
        return min(VERIFY_PAGE_ROWS, budget - result.rows_checked)

    while verify.start_span(p, closed_end, cfg.window_seconds, cfg.span_windows):
        assert p.span is not None
        a = p.span[0]
        done = False
        async with aclosing(audit_repo.verify_pages(p.span, rows=rows, after=p.at)) as pages:
            async for page, last in pages:
                done = last
                if not page:
                    continue
                room = MAX_BREAK_KEYS - len(result.breaks)
                breaks, per_window, used = await asyncio.to_thread(
                    _check_page, page, cfg.window_seconds, room
                )
                result.rows_checked += used
                result.breaks += breaks
                for w, n in per_window.items():
                    p.span_counts[w] = p.span_counts.get(w, 0) + n
                p.at = audit_repo.row_key(page[used - 1])
                if result.oldest_verified is None or a < result.oldest_verified:
                    result.oldest_verified = a
                if len(result.breaks) >= MAX_BREAK_KEYS:
                    return
        if not done:
            return
        result.windows_closed += verify.finish_span(p, cfg.window_seconds, cfg.verify_windows)


async def _report_new_breaks(
    cfg: AuditVerifierConfig, result: AuditVerifierResult, now: float
) -> None:
    """One `audit.tamper_detected` row for the breaks no earlier row reported; raises
    when it is not written. A break stays within reach (a re-scan, the recounted
    windows) for many passes; re-alarming on it every pass would bury a new break among
    repeats."""
    from server.insights.store import audit as audit_repo

    tamper_kinds = ("deletion", "modification", "chain", "signature")
    tamper = [b for b in result.checkpoint_breaks if b.get("kind") in tamper_kinds]
    found = result.breaks + tamper
    if not found:
        return
    # Everything a pass can still find: the windows it walked and the recounted ones.
    oldest = result.oldest_verified if result.oldest_verified is not None else now
    horizon = int(now - oldest) + (cfg.verify_windows + 1) * cfg.window_seconds + cfg.grace_seconds
    try:
        reported = await audit_repo.reported_tamper_keys(horizon)
    except Exception as e:  # noqa: BLE001 — unknown history reports every break (fail loud)
        log.warning("audit verifier: reported-break read failed; reporting all: %s", e)
        reported = set()
    new = [b for b in found if break_key(b) not in reported]
    result.new_breaks = len(new)
    if not new:
        return
    new_rows = [b for b in new if "kind" not in b]
    new_windows = [b for b in new if "kind" in b]
    await audit.emit_strict(
        audit_repo.TAMPER_EVENT,
        org="-",
        namespace="-",
        actor=ACTOR,
        subject={
            "rows_checked": result.rows_checked,
            "break_count": len(new_rows),
            "first_breaks": new_rows[:5],
            "checkpoint_break_count": len(new_windows),
            "first_checkpoint_breaks": new_windows[:5],
            "break_keys": [break_key(b) for b in new],
        },
    )


async def _read_progress(cfg: AuditVerifierConfig) -> tuple[verify.Progress | None, list[Any]]:
    """The newest progress row (None: none, or one that does not decode, which is
    logged and noted) and the requeue rows newer than its last merge; raises when
    either cannot be read."""
    from server.insights.store import audit as audit_repo

    p = None
    subject = await audit_repo.latest_progress(verify.PROGRESS_EVENT)
    if subject is not None:
        try:
            p = verify.decode(subject)
        except ValueError as e:
            log.error("audit verifier: the progress row does not decode; starting afresh: %s", e)
            pass_context.note_failure(e, "audit progress decode")
    since = None if p is None or p.requeued_through is None else p.requeued_through
    if since is not None:
        since -= cfg.grace_seconds
    requeued = []
    for ts, row_hash, body in await audit_repo.system_rows_since(verify.REQUEUE_EVENT, since):
        try:
            starts = [int(s) for s in json.loads(body).get("starts") or []]
        except (ValueError, TypeError, AttributeError):
            log.error("audit verifier: a requeue row does not decode: %s", row_hash)
            starts = []
        requeued.append((ts, row_hash, starts))
    return p, requeued


async def _close_point(cfg: AuditVerifierConfig, now: float) -> float | None:
    """C: windows that end at or before it are closed. The grace, and under the Postgres
    authority the oldest audit row Postgres still owes; None when that cannot be read."""
    close = now - cfg.grace_seconds
    if not pg.enabled():
        return close
    from server.memory.app import pg_delivery

    try:
        owed = await pg_delivery.oldest_owed_audit_ts()
    except Exception as e:  # noqa: BLE001 — a pass that cannot read it closes no window
        log.warning("audit verifier: the audit hold read failed; no window closes: %s", e)
        pass_context.note_failure(e, "audit hold read")
        return None
    return close if owed is None else min(close, owed.timestamp())


async def _run(cfg: AuditVerifierConfig, result: AuditVerifierResult, now: float) -> None:
    from server.workers.registry import pass_deadline_seconds

    stop_at = time.monotonic() + pass_deadline_seconds("audit_verifier") / 2
    window = cfg.window_seconds
    try:
        p, requeued = await _read_progress(cfg)
    except Exception as e:  # noqa: BLE001 — without the watermark the pass verifies nothing
        log.warning("audit verifier: the progress read failed: %s", e)
        pass_context.note_failure(e, "audit progress read")
        return
    close = await _close_point(cfg, now)
    closed_end = None if close is None else int(close) - int(close) % window
    if p is None:
        if closed_end is None:
            return
        p = verify.first_progress(closed_end, window)
        start = datetime.fromtimestamp(p.through, tz=UTC).isoformat()
        log.info("audit verifier: no progress row; starting at %s", start)
    verify.merge(p, verify.requeue_starts(p, requeued, cfg.grace_seconds), window)

    if p.checkpoints_at is None or now - p.checkpoints_at >= cfg.checkpoint_interval_seconds:
        try:
            await run_checkpoints(cfg, result, now=datetime.fromtimestamp(now, UTC))
            verify.merge(p, verify.recounted(p, result.recounts), window)
            p.checkpoints_at = now
        except Exception as e:  # noqa: BLE001 — additive leg, never blocks the row check
            log.warning("audit verifier: checkpoint leg failed (fail-open): %s", e)
            pass_context.note_failure(e, "checkpoints")
        # Whether or not sealing failed: the windows sealed before it still go.
        await _journal(p, result)

    if closed_end is not None:
        await _walk(cfg, p, closed_end, result, stop_at)
        # Work left that this pass could have done: the next pass comes soon.
        result.behind = verify.has_work(p, closed_end)

    try:
        await _report_new_breaks(cfg, result, now)
    except Exception as e:  # noqa: BLE001 — no progress row: the next pass finds them again
        log.warning("audit verifier: the tamper row was not written: %s", e)
        pass_context.note_failure(e, "audit tamper write")
        return
    pass_context.check_stop()
    try:
        await audit.emit_strict(
            verify.PROGRESS_EVENT,
            org="-",
            namespace="-",
            actor=ACTOR,
            subject=verify.encode(p),
        )
    except Exception as e:  # noqa: BLE001 — the next pass repeats this one's work
        log.warning("audit verifier: the progress row was not written: %s", e)
        pass_context.note_failure(e, "audit progress write")
        return
    result.saved = True
    result.lag_seconds = max(int(now - verify.oldest_open(p)), 0)
    result.pending_windows = len(p.pending)


async def run_pass(
    cfg: AuditVerifierConfig | None = None, *, now: float | None = None
) -> AuditVerifierResult:
    """One pass; `now` (epoch seconds) is the wall clock it closes windows by."""
    cfg = cfg or _config_from_settings()
    result = AuditVerifierResult()

    with record_pass("audit_verifier") as rec, sequential_reads():
        await _run(cfg, result, time.time() if now is None else now)
        if result.behind:
            pass_context.mark_behind()
        # Only a pass that saved its progress: the counts describe that row.
        if result.saved:
            pass_context.public_counts(
                lag_seconds=result.lag_seconds,
                pending_windows=result.pending_windows,
                windows_closed=result.windows_closed,
            )
        rec.outcome = {
            "rows_checked": result.rows_checked,
            "breaks": len(result.breaks),
            "windows_sealed": result.windows_sealed,
            "windows_verified": result.windows_verified,
            "windows_closed": result.windows_closed,
            "checkpoint_breaks": len(result.checkpoint_breaks),
            "new_breaks": result.new_breaks,
            "behind": result.behind,
            "windows_unsigned": result.windows_unsigned,
            "notes_unchecked": result.notes_unchecked,
            "receipts_sealed": result.receipts_sealed,
            "receipt_seals_failed": result.receipt_seals_failed,
            "receipt_recounts_failed": result.receipt_recounts_failed,
            "receipt_recounts_skipped": result.receipt_recounts_skipped,
            "checkpoints_journalled": result.checkpoints_journalled,
        }

    if result.breaks:
        log.warning(
            "audit verifier: %d break(s) in %d rows",
            len(result.breaks),
            result.rows_checked,
        )
    return result


__all__ = ["AuditVerifierConfig", "AuditVerifierResult", "run_checkpoints", "run_pass"]
