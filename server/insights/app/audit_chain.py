"""What the audit verifier and `loom compliance verify-chain` both do with a checkpoint:
recount its two streams, check its note against the audit key's history and classify the
window (`server/insights/domain/audit_chain.py`), and sign a newly sealed one. Notes are
signed and checked with `server.core.audit_keys` and nothing else."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from server.core import audit_keys
from server.core.repo_base import _CHClient
from server.insights.domain import audit_chain as chain
from server.insights.domain.audit_checkpoints import Checkpoint
from server.insights.store import audit as audit_repo
from server.insights.store import audit_markers

log = logging.getLogger(__name__)


async def public_keys() -> dict[str, str] | None:
    """The verifier key of every audit key, retired ones included, by key id; None when
    the key history cannot be read, which leaves every note unchecked."""
    try:
        return dict(await audit_keys.public_keys())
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
        and audit_keys.verify_note(cp.note, [vkey])
        and chain.note_body(cp.note) == chain.note_text(cp, seq)
    )
    return "ok" if ok else "bad"


async def sign(cp: Checkpoint, seq: int) -> Checkpoint:
    """`cp` with a note signed by the active audit key, which is read once so the stored
    key id is the key that signed; `cp` unsigned when the key is not available."""
    try:
        key = await audit_keys.active()
        note = await audit_keys.sign_note(chain.note_text(cp, seq), kids=[key.kid])
    except (audit_keys.AuditKeyUnavailable, audit_keys.AuditKeyGone) as e:
        log.warning(
            "audit chain: window %s sealed unsigned: %s",
            cp.window_start.isoformat(),
            type(e).__name__,
        )
        return cp
    return replace(cp, note=note, key_id=key.kid)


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
    *,
    ch: _CHClient | None = None,
) -> list[Recounted]:
    """Each of `checkpoints` (in window order, the first at chain position `first_seq`)
    recounted: its audit rows, its receipt stream when it was sealed (each stream one
    statement per run of windows, `window_stats_many` and `receipt_stats_many`) and its
    note."""
    kw = {"ch": ch} if ch is not None else {}
    audit = await audit_repo.window_stats_many(checkpoints, **kw)
    sealed = [cp for cp in checkpoints if cp.receipts_digest]
    receipts = await audit_markers.receipt_stats_many(sealed, **kw) if sealed else {}
    out = []
    for cp, seq in zip(checkpoints, chain.positions(checkpoints, first_seq), strict=True):
        audit_obs = audit[cp.window_start]
        rcpt_obs = receipts.get(cp.window_start) if cp.receipts_digest else None
        sig = signature(cp, seq, keys)
        verdict = chain.classify_window(cp, audit_obs, rcpt_obs, coverage, sig)
        out.append(Recounted(cp, seq, audit_obs[0], sig, verdict))
    return out
