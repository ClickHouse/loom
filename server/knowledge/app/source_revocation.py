"""A source whose token stays revoked: the clock of its refused turns, its status, and for
a chat source the purge of its copies once the admin-set period has run
(docs/architecture/document-sources.md, "A revoked token"). A rolling Drive source's
copies are purged by the revocation purge instead, queued by its turn once the clock
reads revoked (`source_sync.rolling_revocation`).

A turn whose token check is refused with one of `REVOKED_CODES` starts the clock
(`revoked_since`), or keeps it running; a turn whose token passes, or is refused with any
other word, clears it, and so does a rotation. After `REVOKED_AFTER` of such turns the
source's status is `credential_revoked`. Once the clock has run
`knowledge_source_revoked_purge_days`, each turn hands the source's live copies to
privacy removal with the cause `credential_revoked`, `PURGE_SLICE` at a time under the
namespace's sources lease, each slice only while the source still holds the credential
that was refused and its clock still runs; a legal hold defers what it covers. The first
turn that finds no live copy left writes one `knowledge.source.copies_purged` audit row,
the receipt, and right after it records when (`revoked_purged_at`) under the lease, so
no later turn of the run writes another."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from server.auth import machines
from server.core import ch
from server.core.ch import sequential_reads
from server.core.datetimes import parse_iso_aware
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

# Slack's error words for a token whose app was removed, whose bot user or workspace was
# deleted, or that its workspace no longer lets in, and `TOKEN_REFUSED`, the folder store's
# token endpoint refusing a shared credential. Any other refusal never starts the clock:
# `invalid_auth` among them, which a call from outside the workspace's allowed IP ranges
# also gets.
TOKEN_REFUSED: Final = "token_refused"
REVOKED_CODES: Final = frozenset(
    {"token_revoked", "account_inactive", "team_access_not_granted", TOKEN_REFUSED}
)
REVOKED_AFTER: Final = timedelta(hours=24)  # not a setting: refusals before the status says so
# not a setting: a rolling source's second refused turn this far past its first reads
# revoked, so one refused exchange queues no purge; a quarter of the purge bound at most
# (`rolling_after`)
ROLLING_REVOKED_AFTER: Final = timedelta(minutes=10)
PURGE_SLICE: Final = 200  # not a setting: addresses one removal call names under the lease
CAUSE: Final = "credential_revoked"


def note_turn(
    detail: Mapping[str, Any], *, refused_code: str | None, now: datetime
) -> dict[str, str]:
    """The sync-state keys a turn writes about a revoked token. `refused_code` None: the
    token passed, and the clock clears. One of `REVOKED_CODES`: the clock starts at `now`
    unless it runs. Any other word, '' included, clears it too: the revoked refusals are
    no longer consecutive. A turn that got no answer about the token (a network error, a
    rate limit, a 5xx) does not call this, so the clock is kept."""
    if refused_code not in REVOKED_CODES:
        return domain.revoked_clock_cleared(detail)
    since = str(detail.get("revoked_since") or "")
    if parse_iso_aware(since) is None:
        since = slack_domain.iso_second(now)
    return {"revoked_since": since}


def status_of(keys: Mapping[str, Any], now: datetime, *, after: timedelta = REVOKED_AFTER) -> str:
    """`credential_revoked` once the clock in `keys` has run `after`, else
    `credential_invalid`."""
    since = parse_iso_aware(keys.get("revoked_since"))
    if since is not None and now - since >= after:
        return domain.CREDENTIAL_REVOKED
    return "credential_invalid"


def rolling_after(purge_s: int) -> timedelta:
    """How long a rolling source's token stays refused before it reads revoked:
    `ROLLING_REVOKED_AFTER`, or a quarter of the purge bound `purge_s` when that is less,
    so the purge it queues is still done within the bound of the first refusal."""
    return min(ROLLING_REVOKED_AFTER, timedelta(seconds=purge_s) / 4)


async def purge_if_due(
    src: KnowledgeSource,
    detail: Mapping[str, Any],
    result: sync.TurnResult,
    *,
    code: str,
    days: int,
    now: datetime,
    run: sync.Pass,
    held: HeldSet,
) -> None:
    """Log the refusal (`code`) with when the purge is due, then hand the source's live
    copies to privacy removal once its clock (`detail`, the sync state with this turn's
    keys) has run `days`, unheld ones first, until the pass bound, with the counts added
    to `result`; nothing before every process knows the cause. A turn that finds none
    left, but those a hold deferred, writes the receipt once."""
    since = parse_iso_aware(detail.get("revoked_since"))
    if since is None:
        return
    due = since + timedelta(days=days)
    log.warning(
        "slack source %s/%s: token refused (%s) since %s; purge at %s",
        src.namespace,
        src.name,
        code,
        since.isoformat(),
        due.isoformat(),
    )
    if now < due:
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
            await _receipt(src, ns, since, now)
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


async def _running(
    src: KnowledgeSource, since: datetime, *, maps: bool
) -> tuple[KnowledgeSource, dict[str, str]] | None:
    """The source read again with its sync state, under the sources lease the caller
    holds, which a rotation's write takes too; None once the source is gone, holds
    another credential, items or config, or its clock no longer runs from `since`. Read
    with the maps (`maps`) only to write the state back."""
    with sequential_reads():
        fresh = await source_ops.current_native_source(src)
        if fresh is None or source_ops._moved(fresh, src):
            return None
        states = await store.read_states(
            fresh.org, fresh.namespace, {fresh.name: fresh.source_id}, maps=maps
        )
    state = states.get(fresh.name) or {}
    started = domain.json_object(state.get("detail", "")).get("revoked_since")
    return (fresh, state) if parse_iso_aware(started) == since else None


async def _remove_slice(
    src: KnowledgeSource,
    ns: str,
    since: datetime,
    uris: Sequence[str],
    run: sync.Pass,
    held: HeldSet,
) -> RemoveResult | None:
    """One slice handed to privacy removal under the namespace's sources lease; None,
    removing nothing, once the clock no longer runs from `since` (`_running`)."""
    async with source_ops.sources_lease(src.org, src.namespace):
        if await _running(src, since, maps=False) is None:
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
            decided=document_removals.decided_for(src, "revocation"),
        )


async def _receipt(src: KnowledgeSource, ns: str, since: datetime, now: datetime) -> None:
    """The receipt with the records of the run that began at `since`, then
    `revoked_purged_at` under the sources lease while that run goes on, so the mark does
    not wait for the turn's end; a receipt or a mark that could not be written is written
    by a later turn."""
    try:
        counts = await removals_store.state_counts(
            src.org, ns, cause=CAUSE, source_name=src.name, since=since
        )
        removed = counts.get("removed", 0) + counts.get("purged", 0)
        deferred = counts.get("deferred", 0)
        await write_receipt(
            src,
            cause=CAUSE,
            removed=removed,
            deferred=deferred,
            # Counts a copy in the mirror only where the mirror, its home, counted one.
            mirrored=ns != src.namespace and removed + deferred > 0,
            actor=SYNC_WORKER_ACTOR,
            now=now,
        )
        async with source_ops.sources_lease(src.org, src.namespace):
            if running := await _running(src, since, maps=True):
                await source_ops._update_state(
                    *running, {"revoked_purged_at": slack_domain.iso_second(now)}
                )
    except Exception as e:  # noqa: BLE001 — an unwritten receipt or mark is written by a later turn
        log.warning(
            "slack source %s/%s: purge receipt or its mark not written: %s",
            src.namespace,
            src.name,
            type(e).__name__,
        )


async def write_receipt(
    src: KnowledgeSource,
    *,
    cause: str,
    removed: int,
    deferred: int,
    mirrored: bool,
    actor: str,
    now: datetime,
) -> None:
    """One `removals.COPIES_PURGED` audit row in the source's namespace, where its admins
    read the audit log: the source, the cause, the records removed and deferred, whether
    they count a copy in the namespace's mirror (`mirrored`), and when. Ids, names, counts
    and times only. Raises when the row is not written."""
    subject = removals.receipt_subject(
        source=src.name,
        source_id=src.source_id,
        kind=src.kind,
        cause=cause,
        mechanism="revocation",
        removed=removed,
        deferred=deferred,
        done_at=slack_domain.iso_second(now),
        mirrored=mirrored,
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
    "PURGE_SLICE",
    "REVOKED_AFTER",
    "REVOKED_CODES",
    "ROLLING_REVOKED_AFTER",
    "TOKEN_REFUSED",
    "note_turn",
    "purge_if_due",
    "rolling_after",
    "status_of",
    "write_receipt",
]
