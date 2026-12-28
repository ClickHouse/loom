"""What the audit verifier and `loom compliance verify-chain` both do with a checkpoint:
recount its two streams, check its note against the audit key's history and classify the
window (`server/insights/domain/audit_chain.py`), and sign a newly sealed one. Notes are
signed and checked through `audit_signing` alone, which reads the key history from the
governance journal when a journal store is configured."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from server.core.repo_base import _CHClient
from server.insights.app import audit_signing
from server.insights.domain import audit_chain as chain
from server.insights.domain.audit_checkpoints import Checkpoint
from server.insights.store import audit as audit_repo

log = logging.getLogger(__name__)


async def public_keys() -> dict[str, str] | None:
    """The verifier key of every audit key of the history (`audit_signing.history`),
    retired ones included, by key id; None when the history cannot be read, which leaves
    every note unchecked."""
    try:
        return {e.kid: e.vkey for e in await audit_signing.history()}
    except Exception as e:  # noqa: BLE001 — an unread history is reported, never a break
        log.warning("audit chain: the audit key history read failed: %s", type(e).__name__)
        return None


def signature(cp: Checkpoint, seq: int, keys: Mapping[str, str] | None) -> chain.Signature:
    """`none` for an unsigned checkpoint, `unchecked` with no key history, `ok` when the
    note verifies under the key it names and its text is this window's at `seq`, else
    `bad`."""
    if not cp.note:
        return "none"
    if keys is None:
        return "unchecked"
    vkey = keys.get(cp.key_id)
    ok = (
        vkey is not None
        and audit_signing.verifies(cp.note, vkey)
        and chain.note_body(cp.note) == chain.note_text(cp, seq)
    )
    return "ok" if ok else "bad"


async def sign(cp: Checkpoint, seq: int) -> Checkpoint:
    """`cp` with a note signed by the active audit key, its key id the key that signed;
    `cp` unsigned when the key is not available (`audit_signing.sign`)."""
    try:
        note, kid = await audit_signing.sign(chain.note_text(cp, seq))
    except (audit_signing.AuditKeyUnavailable, audit_signing.AuditKeyGone) as e:
        log.warning(
            "audit chain: window %s sealed unsigned: %s",
            cp.window_start.isoformat(),
            type(e).__name__,
        )
        return cp
    return replace(cp, note=note, key_id=kid)


@dataclass(frozen=True)
class Recounted:
    cp: Checkpoint
    seq: int
    audit_count: int
    signature: chain.Signature
    verdict: chain.Verdict


async def recount(
    checkpoints: Sequence[Checkpoint],
    first_seq: int,
    keys: Mapping[str, str] | None,
    coverage: Mapping[str, datetime | None],
    receipts: Mapping[datetime, chain.ReceiptObs],
    *,
    ch: _CHClient | None = None,
) -> list[Recounted]:
    """Each of `checkpoints` (in window order, the first at chain position `first_seq`)
    recounted: its audit rows (one statement per run of windows, `window_stats_many`), its
    receipt stream as `receipts` read it (`audit_markers.receipt_stats_many`) and its note.
    A receipt-sealed window `receipts` does not hold is classified on its audit rows."""
    kw = {"ch": ch} if ch is not None else {}
    audit = await audit_repo.window_stats_many(checkpoints, **kw)
    out = []
    for cp, seq in zip(checkpoints, chain.positions(checkpoints, first_seq), strict=True):
        audit_obs = audit[cp.window_start]
        rcpt_obs = receipts.get(cp.window_start) if cp.receipts_digest else None
        sig = signature(cp, seq, keys)
        verdict = chain.classify_window(cp, audit_obs, rcpt_obs, coverage, sig)
        out.append(Recounted(cp, seq, audit_obs[0], sig, verdict))
    return out
