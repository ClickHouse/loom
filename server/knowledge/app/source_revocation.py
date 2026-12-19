"""A chat source whose token stays revoked: the clock of its refused turns, its status,
and the purge of its copies once the admin-set period has run
(docs/architecture/document-sources.md, "A revoked token").

A turn whose token check is refused with one of `REVOKED_CODES` starts the clock
(`revoked_since`), or keeps it running; a turn whose token passes, or is refused with any
other word, clears it, and so does a rotation. After `REVOKED_AFTER` of such turns the
source's status is `credential_revoked`. Once the clock has run
`knowledge_source_revoked_purge_days`, each turn hands the source's live copies to
privacy removal with the cause `credential_revoked`, `PURGE_SLICE` at a time under the
namespace's sources lease, each slice only while the source still holds the credential
that was refused and its clock still runs; a legal hold defers what it covers. The first
turn that finds no live copy left writes one `knowledge.source.copies_purged` audit row,
the receipt, and records when (`revoked_purged_at`), so it is written once a run."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from server.auth import machines
from server.core import ch
from server.core.ch import sequential_reads
from server.knowledge.app import document_removals
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.app.document_removals import RemoveResult
from server.knowledge.domain import removals
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import sources as domain
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, home
from server.knowledge.store import document_removals as removals_store
from server.knowledge.store import sources as store
from server.observability import audit

log = logging.getLogger(__name__)

# Slack's error words for a token its workspace revoked, deactivated or no longer lets in;
# any other refusal (an uninstall's `invalid_auth` among them) never starts the clock.
REVOKED_CODES: Final = frozenset({"token_revoked", "account_inactive", "team_access_not_granted"})
REVOKED_AFTER: Final = timedelta(hours=24)  # not a setting: refusals before the status says so
PURGE_SLICE: Final = 200  # not a setting: addresses one removal call names under the lease
CAUSE: Final = "credential_revoked"
STATUS: Final = "credential_revoked"
# The sync-state keys of one run of revoked refusals, all cleared together.
CLOCK_KEYS: Final = ("revoked_since", "revoked_code", "revoked_purged_at")


def cleared(detail: Mapping[str, Any]) -> dict[str, str]:
    """The keys that stop a running clock, {} when none runs."""
    return dict.fromkeys(CLOCK_KEYS, "") if any(detail.get(k) for k in CLOCK_KEYS) else {}


def note_turn(
    detail: Mapping[str, Any], *, refused_code: str | None, now: datetime
) -> dict[str, str]:
    """The sync-state keys a turn writes about a revoked token. `refused_code` None: the
    token passed, and the clock clears. One of `REVOKED_CODES`: the clock starts at `now`
    unless it runs. Any other word, '' included, clears it too: the revoked refusals are
    no longer consecutive. A turn that got no answer about the token (a network error, a
    rate limit, a 5xx) does not call this, so the clock is kept."""
    if refused_code not in REVOKED_CODES:
        return cleared(detail)
    since = str(detail.get("revoked_since") or "")
    if slack_domain.aware(since) is None:
        since = slack_domain.iso_second(now)
    return {"revoked_since": since, "revoked_code": refused_code}


def status_of(keys: Mapping[str, Any], now: datetime) -> str:
    """`credential_revoked` once the clock in `keys` has run `REVOKED_AFTER`, else
    `credential_invalid`."""
    since = slack_domain.aware(keys.get("revoked_since"))
    return STATUS if since is not None and now - since >= REVOKED_AFTER else "credential_invalid"


async def purge_if_due(
    src: KnowledgeSource,
    detail: Mapping[str, Any],
    result: sync.TurnResult,
    *,
    days: int,
    now: datetime,
    run: sync.Pass,
    held: HeldSet,
) -> None:
    """Hand the source's live copies to privacy removal once its clock (`detail`, the sync
    state with this turn's keys) has run `days`, unheld ones first, until the pass bound,
    with the counts added to `result`; nothing before every process knows the cause. A
    turn that finds none left, but those a hold deferred, writes the receipt once."""
    since = str(detail.get("revoked_since") or "")
    due = domain.revoked_purge_at(since, days)
    if due is None or now < due:
        return
    if not await machines.fleet_at(ch.get_client(), domain.REVOKED_PURGE_MIGRATION):
        return
    ns, tag = home(src)
    with sequential_reads():  # a replica behind the last removal would hide a copy
        copies = await store.every_copy(src.org, ns, tag)
    deferred = (
        await document_removals.deferred_uris(src.org, ns, source_name=src.name)
        if copies and not held.empty()
        else set()
    )
    uris = [c["source_uri"] for c in copies if c["source_uri"] not in deferred]
    if not uris:
        if not detail.get("revoked_purged_at"):
            await _receipt(src, ns, since, now, result)
        return
    uris.sort(key=lambda u: bool(held.covers(src.name, u)))
    for start in range(0, len(uris), PURGE_SLICE):
        if bound := run.cut_by():
            result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
            return
        done = await _remove_slice(src, ns, since, uris[start : start + PURGE_SLICE], run, held)
        if done is None:
            return
        result.removed += len(done.removed)
        result.deferred += len(done.deferred)


async def _remove_slice(
    src: KnowledgeSource,
    ns: str,
    since: str,
    uris: Sequence[str],
    run: sync.Pass,
    held: HeldSet,
) -> RemoveResult | None:
    """One slice handed to privacy removal under the namespace's sources lease, which a
    rotation's write takes too; None, removing nothing, once the source is gone, holds
    another credential or config, or its clock no longer runs from `since`."""
    async with source_ops.sources_lease(src.org, src.namespace):
        with sequential_reads():
            fresh = await source_ops.current_native_source(src)
        if fresh is None or source_ops._moved(fresh, src):
            return None
        state = await source_ops._read_state(fresh)
        if domain.json_object(state.get("detail", "")).get("revoked_since") != since:
            return None
        return await document_removals.privacy_remove(
            src.org,
            ns,
            uris,
            cause=CAUSE,
            source=src,
            pass_id=run.pass_id,
            actor=SYNC_WORKER_ACTOR,
            held=held,
        )


async def _receipt(
    src: KnowledgeSource, ns: str, since: str, now: datetime, result: sync.TurnResult
) -> None:
    """The receipt with the run's records, and `revoked_purged_at` once it is written; a
    receipt that could not be written is written by a later turn."""
    started = slack_domain.aware(since)
    assert started is not None  # purge_if_due runs only on a running clock
    try:
        counts = await removals_store.state_counts(
            src.org, ns, cause=CAUSE, source_name=src.name, since=started
        )
        await write_receipt(
            src,
            cause=CAUSE,
            removed=counts.get("removed", 0) + counts.get("purged", 0),
            deferred=counts.get("deferred", 0),
            actor=SYNC_WORKER_ACTOR,
            now=now,
        )
    except Exception as e:  # noqa: BLE001 — an unwritten receipt is written by the next turn
        log.warning(
            "slack source %s/%s: purge receipt not written: %s",
            src.namespace,
            src.name,
            type(e).__name__,
        )
        return
    result.kind_state["revoked_purged_at"] = slack_domain.iso_second(now)


async def write_receipt(
    src: KnowledgeSource, *, cause: str, removed: int, deferred: int, actor: str, now: datetime
) -> None:
    """One `removals.COPIES_PURGED` audit row in the source's namespace, where its admins
    read the audit log: the source, the cause, the records removed and deferred, and when.
    Ids, names, counts and times only. Raises when the row is not written."""
    subject = removals.receipt_subject(
        source=src.name,
        source_id=src.source_id,
        kind=src.kind,
        cause=cause,
        mechanism="revocation",
        removed=removed,
        deferred=deferred,
        done_at=slack_domain.iso_second(now),
    )
    await audit.emit_strict(
        removals.COPIES_PURGED,
        org=src.org,
        namespace=src.namespace,
        actor=actor,
        subject=subject,
    )


__all__ = [
    "CAUSE",
    "CLOCK_KEYS",
    "PURGE_SLICE",
    "REVOKED_AFTER",
    "REVOKED_CODES",
    "STATUS",
    "cleared",
    "note_turn",
    "purge_if_due",
    "status_of",
    "write_receipt",
]
