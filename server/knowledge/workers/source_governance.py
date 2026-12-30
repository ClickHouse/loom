"""The source governance worker: purges what a rolling source derived once its credential
was revoked (the revocation leg, `server.knowledge.app.revocation_purge`), applies due
source changes, removes documents past their source's retention
(`server.knowledge.app.source_governance`), removes what a rolling source holds past its
window (the rolling leg, `server.knowledge.app.rolling_sweep`), runs what a released legal
hold let go (the release leg, `server.knowledge.app.hold_release`, and under the Postgres
authority its part on content shards, `server.knowledge.app.content_holds`), brings the
copies of every card owner to its card's tags (the catalogue leg,
`server.knowledge.app.catalog_leg`), rewrites the stored meeting maps that name a person on
their namespace's attribution opt-out list (the opt-out leg,
`server.knowledge.app.attribution_optout`), counts the source extractor versions whose audit
is below the precision floor for their alert (the floor leg,
`server.knowledge.app.link_audits`), and computes each namespace's daily mode advice (the
advice leg, `server.knowledge.app.mode_advice`), even when source syncing is off
(docs/architecture/source-governance.md, docs/architecture/legal-holds.md).

The revocation leg runs first and starts no entry past a quarter of the pass's deadline;
the per-source legs start no source past half of it and the rolling leg none past
`ROLLING_SHARE` of it, and a failure of theirs is noted on the pass, not raised, so the
release leg runs in every pass; the catalogue leg runs after it, then the opt-out leg, the
floor leg, and the advice leg last, so it takes no time from another leg; it starts no
namespace later than a namespace's reads and write need before the deadline, and what it
leaves waits for a later pass, since advice is due once a day. A pass that left work it
could do at once (a revocation entry left pending, a source with removals left, a
namespace cut by its record bound, a rolling source not reached, changed namespaces the
pass did not reach, a released hold or a wait the content shards' part left, an owner left
with copies to retag, a listed namespace with maps left to rewrite) marks itself behind,
so the next one runs `knowledge_source_governance_behind_interval_seconds` later; a pass
with nothing left, or whose only failures are the floor and advice legs', waits the
worker's interval.
"""

from __future__ import annotations

import logging
import time

from server.core import pg
from server.core.ch import query_tag
from server.knowledge.app import (
    attribution_optout,
    catalog_leg,
    content_erasure,
    content_holds,
    hold_release,
    link_audits,
    mode_advice,
    revocation_purge,
    rolling_sweep,
    source_governance,
)
from server.knowledge.store import revocation_queue
from server.observability import metrics_gauges
from server.workers import pass_context
from server.workers.status import record_pass, set_worker_identity

log = logging.getLogger(__name__)

WORKER = "knowledge_source_governance"
MAX_PASS_SECONDS = 600.0  # not a setting: within the 900 s cadence
# not a setting: the revocation leg starts no entry past a quarter of the deadline, so the
# sources and release legs keep their shares
REVOCATION_SHARE = 0.25
# not a setting: the per-source legs start no source past half the deadline, so the
# release leg runs in every pass
SOURCES_SHARE = 0.5
ROLLING_SHARE = 0.7  # not a setting: the rolling leg starts no source past it
RELEASE_SHARE = hold_release.RELEASE_SHARE  # no batch of either leg starts past it
# not a setting: the catalogue leg's refresh phase starts no source past it, a share of
# its own that no retag can take
REFRESH_SHARE = 0.85
CATALOG_SHARE = 0.95  # not a setting: the catalogue leg starts no owner past it


async def run_pass() -> dict[str, int]:
    set_worker_identity(WORKER)
    started = time.monotonic()
    reads = source_governance.PassReads()  # deployment-wide reads, made once for its legs
    with record_pass(WORKER) as rec:
        revoked = await _revocation_leg(stop_at=started + MAX_PASS_SECONDS * REVOCATION_SHARE)
        set_worker_identity(WORKER)
        tally = await _sources_leg(reads, stop_at=started + MAX_PASS_SECONDS * SOURCES_SHARE)
        set_worker_identity(WORKER)
        rolling = await _rolling_leg(reads, stop_at=started + MAX_PASS_SECONDS * ROLLING_SHARE)
        set_worker_identity(WORKER)
        leg = await hold_release.run_pass(stop_at=started + MAX_PASS_SECONDS * RELEASE_SHARE)
        set_worker_identity(WORKER)
        held = await _content_holds_leg(stop_at=started + MAX_PASS_SECONDS * RELEASE_SHARE)
        set_worker_identity(WORKER)
        catalog = await _catalog_leg(
            reads,
            refresh_stop_at=started + MAX_PASS_SECONDS * REFRESH_SHARE,
            stop_at=started + MAX_PASS_SECONDS * CATALOG_SHARE,
        )
        set_worker_identity(WORKER)
        optout = await _optout_leg(stop_at=started + MAX_PASS_SECONDS)
        set_worker_identity(WORKER)
        failed_before = _failures()
        await _extractor_floor_leg(stop_at=started + MAX_PASS_SECONDS)
        set_worker_identity(WORKER)
        advice = await _advice_leg(
            reads, stop_at=started + MAX_PASS_SECONDS - mode_advice.ADVICE_NAMESPACE_S
        )
        if failed_before == 0 and _failures() > 0:
            # The floor and advice legs' failures alone: the gauge keeps its last count
            # until it ages out and a failed namespace is due again a day later, so a sooner
            # pass would repeat every other leg's reads for nothing.
            pass_context.skip_partial_retry()
        rec.outcome = {
            "revocation": revoked.outcome(),
            "sources": tally.counts(),
            "rolling": rolling.counts(),
            "release": leg.outcome(),
            "content_holds": held.counts(),
            "catalog": catalog.counts(),
            "optout": optout.counts(),
            "advice": advice.counts(),
        }
    pass_context.public_counts(**revoked.counts())
    pass_context.public_counts(**tally.counts())
    pass_context.public_counts(**rolling.counts())
    pass_context.public_counts(**catalog.counts())
    pass_context.public_counts(**optout.counts())
    pass_context.public_counts(**advice.counts())
    pass_context.public_counts(
        released=leg.released,
        cancelled=leg.cancelled,
        held_unreadable=leg.held_unreadable,
        erasures_finished=leg.erasures_finished,
    )
    if (
        revoked.behind
        or tally.behind
        or rolling.behind
        or leg.behind
        or held.left
        or catalog.behind
        or optout.behind
    ):
        # Per-source, per-namespace and per-owner failures are caught: one must not
        # stretch the behind wait to the partial-retry wait.
        pass_context.mark_behind(despite_failures=True)
    elif not (
        revoked.any()
        or tally.any()
        or rolling.any()
        or leg.any()
        or held.any()
        or catalog.any()
        or optout.any()
        or advice.any()
    ):
        pass_context.mark_idle()
    return {
        **revoked.counts(),
        **tally.counts(),
        **rolling.counts(),
        **leg.counts(),
        **catalog.counts(),
        **optout.counts(),
        **advice.counts(),
    }


def _failures() -> int:
    """The failures noted on the pass so far."""
    ctx = pass_context.current()
    return ctx.count if ctx is not None else 0


async def _content_holds_leg(*, stop_at: float) -> content_holds.Released:
    """Under the Postgres authority, the release leg's part on content shards: the hold rule
    and the key deletion of each hold released, then the user erasures their holds kept a
    document from. Each step goes on to the others after the failure of one hold, shard or
    namespace, which it notes on the pass, or counts `unreadable` where a namespace's holds
    cannot be read; a failure that stops a step is noted here and leaves the rest to a later
    pass. The tally's `left` marks the pass behind: it is set for work a pass could do at
    once, which such a failure is not."""
    released = content_holds.Released()
    if not pg.enabled():
        return released
    with query_tag("worker.knowledge_source_governance.content_holds"):
        try:
            await content_holds.release_holds(released, stop_at)
            await content_erasure.finish_waits(released, stop_at)
        except Exception as e:  # noqa: BLE001 — the content shards' release must not stop the pass
            pass_context.note_failure(e, "content legal holds")
            log.warning("%s: content legal holds left for a later pass: %s", WORKER, e)
    return released


async def _revocation_leg(*, stop_at: float) -> revocation_purge.Tally:
    """The revocation leg's tally, an empty one when the queue could not be read; then the
    gauge of the entries it left overdue, so an entry it finished counts no longer, and
    one the queue's failure keeps counts on."""
    try:
        tally = await revocation_purge.run_leg(stop_at=stop_at)
    except Exception as e:  # noqa: BLE001 — an unread revocation queue must not stop the other legs
        pass_context.note_failure(e, "revocation purge")
        tally = revocation_purge.Tally()
    try:
        metrics_gauges.set_revocation_overdue(await revocation_queue.overdue())
    except Exception as e:  # noqa: BLE001 — an unread count leaves the gauge to age out, the legs run
        pass_context.note_failure(e, "revocation purge")
    return tally


async def _sources_leg(
    reads: source_governance.PassReads, *, stop_at: float
) -> source_governance.Tally:
    """The per-source legs' tally; an empty one when a deployment-wide read failed."""
    try:
        return await source_governance.run_once(stop_at=stop_at, reads=reads)
    except Exception as e:  # noqa: BLE001 — the sources leg must not stop the release leg
        pass_context.note_failure(e, "source governance")
        return source_governance.Tally()


async def _rolling_leg(
    reads: source_governance.PassReads, *, stop_at: float
) -> rolling_sweep.Tally:
    """The rolling leg's tally; an empty one when a deployment-wide read failed."""
    try:
        return await rolling_sweep.run_once(stop_at=stop_at, reads=reads)
    except Exception as e:  # noqa: BLE001 — the rolling leg must not stop the release leg
        pass_context.note_failure(e, "rolling sweep")
        return rolling_sweep.Tally()


async def _catalog_leg(
    reads: source_governance.PassReads, *, refresh_stop_at: float, stop_at: float
) -> catalog_leg.Tally:
    """The catalogue leg's tally; an empty one when a deployment-wide read failed."""
    try:
        return await catalog_leg.run_once(
            refresh_stop_at=refresh_stop_at, stop_at=stop_at, reads=reads
        )
    except Exception as e:  # noqa: BLE001 — a failed catalogue read must not fail the other legs
        pass_context.note_failure(e, "catalog retag")
        return catalog_leg.Tally()


async def _optout_leg(*, stop_at: float) -> attribution_optout.LegTally:
    """The opt-out leg's tally; an empty one when a read of the listed namespaces or of
    the leg's states failed (one namespace's failed rewrite is noted by the leg)."""
    try:
        return await attribution_optout.optout_leg(stop_at=stop_at)
    except Exception as e:  # noqa: BLE001 — a failed opt-out rewrite must not fail the other legs
        pass_context.note_failure(e, "attribution opt-out")
        return attribution_optout.LegTally()


async def _advice_leg(reads: source_governance.PassReads, *, stop_at: float) -> mode_advice.Tally:
    """The advice leg's tally; an empty one when a deployment-wide read failed (one
    namespace's failed advice is noted by the leg)."""
    try:
        return await mode_advice.run_pass(reads, stop_at=stop_at)
    except Exception as e:  # noqa: BLE001 — advice must not fail the governance pass
        pass_context.note_failure(e, "mode advice")
        return mode_advice.Tally()


async def _extractor_floor_leg(*, stop_at: float) -> None:
    """Count the current extractor versions below the precision floor for the alert's
    gauge, each org the pass's deadline leaves unread as the last pass that read it
    counted it. A failed read, or a count that has not yet reached every labelled org
    (`link_audits.below_floor_count`), publishes nothing and leaves the last count to
    age out."""
    try:
        with query_tag("worker.knowledge_source_governance.extractor_floor"):
            n = await link_audits.below_floor_count(stop_at=stop_at)
    except Exception as e:  # noqa: BLE001 — a failed count must not fail the other legs
        pass_context.note_failure(e, "extractor floor")
        return
    if n is not None:
        metrics_gauges.set_extractors_below_floor(n)
