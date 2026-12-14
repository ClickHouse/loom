"""What a published document write does beside storing the document.

Every route that publishes or deletes a document calls one of these, inside its claim,
right after the insert: the document's sections and anchors are recorded
(`anchoring`), with the sources it names and its source mark (`link_effects`), the
pages built from it are marked when its title or text changed or it went, and a hidden
passage that arrived after a person's review is audited. A multi-document route hands its
documents over at once; they are planned a few at a time over one read of their parse
records and open marks, and inserted in waves, one insert per table a wave.

The effects never fail a write that was stored: a failure is logged and counted, the
document answers no anchor warnings, and its parse record stays behind its text until
the next parse. The one exception is a write that sent `derived_from`: the list is in no
text a later parse could read it from, so a failure to write its own edges fails the
call, which the caller retries.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import batched

from server.auth.context import current_auth
from server.core.background import bounded_gather
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.api.models_anchors import AnchorWarningOut
from server.knowledge.app import anchor_views, anchoring, client_channel, link_effects
from server.knowledge.app.anchoring import AnchorOutcome, RevisionPlan, WaveReads, WriterReads
from server.knowledge.app.code_readers import CodeReaders
from server.knowledge.app.link_effects import InertEdges, LinkItem, LinkOutcome, LinkWave
from server.knowledge.app.link_targets import LinkPlan
from server.knowledge.app.source_claims import ClaimNested
from server.knowledge.domain import hidden_text
from server.knowledge.store.document_marks import DocIdentity
from server.knowledge.store.documents import DocumentInsertRow, DocumentRow, row_of
from server.observability import audit
from server.observability.budget_shape import note_budget_shape
from server.observability.metrics import record_document_anchoring
from server.settings import settings

log = logging.getLogger("loom.knowledge.document_effects")

EFFECTS_CONCURRENCY = 8  # not a setting: documents planned at once (index reads and CPU)
WAVE_MAX = 100  # not a setting: documents one write wave inserts
_LOGGED_URIS = 3  # not a setting: the documents one deferral log line names


@dataclass(frozen=True)
class WriteContext:
    """One document a route just stored."""

    org: str
    namespace: str
    source_uri: str
    route: str
    actor: str
    prior: DocumentRow | None  # the source's row the write replaced
    row: DocumentRow | None  # the row it stored; None for a delete
    # the client channel the request stated (`client_channel.resolve`); None: none stated
    client_channel: str | None = None
    # the write's resolved `derived_from` (`link_targets.resolve`); None: not sent
    links: LinkPlan | None = None
    # what the write does to the edges a deleted `prior` left live and inert
    inert_edges: InertEdges = "end"

    @classmethod
    def stored(
        cls,
        row: DocumentInsertRow,
        *,
        route: str,
        actor: str,
        prior: DocumentRow | None,
        client_channel: str | None = None,
        links: LinkPlan | None = None,
        inert_edges: InertEdges = "end",
    ) -> WriteContext:
        """A route's published `row`, written over `prior`."""
        # not served: the published row the write's effects run on
        org, ns, uri = row["org"], row["namespace"], row["source_uri"]
        return cls(
            org, ns, uri, route, actor, prior, row_of(row), client_channel, links, inert_edges
        )

    def item(self) -> LinkItem:
        channel = client_channel.resolve(self.client_channel, actor=self.actor)
        key = (self.namespace, self.source_uri)
        return LinkItem(
            key, self.prior, self.row, self.links, self.actor, channel, self.inert_edges
        )

    @classmethod
    def deleted(cls, prior: DocumentRow, *, route: str, actor: str) -> WriteContext:
        """A route's tombstone over the live `prior`."""
        return cls(prior.org, prior.namespace, prior.source_uri, route, actor, prior, None)


def warnings_out(outcome: AnchorOutcome) -> list[AnchorWarningOut]:
    """A write's anchor warnings as its answer carries them, each with its sentence."""
    return [anchor_views.warning_out(w) for w in outcome.warnings]


def _writer_reads(org: str) -> WriterReads | None:
    """Whether the writer reads a code namespace: the principal's own access, also on a
    deployment without authentication, asked once per code namespace for a whole wave;
    None for a write no principal makes (a worker's), which reads what its own rules
    allow."""
    if current_auth() is not None or not settings.auth_actually_required():
        return CodeReaders(org).reads
    return None


async def _plan(
    ctx: WriteContext, at: datetime, writer_reads: WriterReads | None, wave: WaveReads
) -> RevisionPlan:
    channel = client_channel.resolve(ctx.client_channel, actor=ctx.actor)
    if ctx.row is None:
        prior = ctx.prior
        identity = (
            DocIdentity(prior.agent, prior.user_id, prior.session_id)
            if prior is not None
            else DocIdentity("-", "-", "-")
        )
        return await anchoring.delete_plan(
            ctx.org,
            ctx.namespace,
            ctx.source_uri,
            writer=ctx.actor,
            identity=identity,
            at=at,
            wave=wave,
            channel=channel,
        )
    return await anchoring.plan_revision(
        ctx.row,
        writer=ctx.actor,
        writer_reads=writer_reads,
        at=at,
        prior=ctx.prior,
        wave=wave,
        close=anchoring.close_of(ctx.row, ctx.actor, at, channel=channel),
    )


def _log_deferred(failed: Sequence[tuple[WriteContext, BaseException]]) -> None:
    """One line for the documents of a wave whose anchoring is deferred: how many, the
    first few and the causes."""
    if not failed:
        return
    named = ", ".join(f"{c.org}/{c.namespace}/{c.source_uri}" for c, _ in failed[:_LOGGED_URIS])
    causes = ", ".join(sorted({type(e).__name__ for _, e in failed}))
    log.warning("anchoring deferred for %d documents (%s): %s", len(failed), named, causes)


def _deferred(ms: float) -> AnchorOutcome:
    record_document_anchoring(outcome="deferred", ms=ms, rows_written=0)
    return AnchorOutcome(deferred=True)


def _recorded(ctx: WriteContext, plan: RevisionPlan, ms: float) -> AnchorOutcome:
    if ctx.row is None:
        outcome = "deleted"
    else:
        outcome = "parsed" if plan.parse is not None else "restamped"
    rows = len(plan.anchors) + (plan.parse is not None)
    record_document_anchoring(outcome=outcome, ms=ms, rows_written=rows)
    return plan.outcome


def _ms_since(started: float) -> float:
    return (time.perf_counter() - started) * 1000


async def _planned(
    ctxs: Sequence[WriteContext], at: datetime, wave: WaveReads
) -> list[RevisionPlan | BaseException]:
    """The plan of each of `ctxs`, or the error that stopped it, made a few at a time over
    the wave's shared reads."""
    reads = {org: _writer_reads(org) for org in {c.org for c in ctxs}}
    plans = await bounded_gather(
        EFFECTS_CONCURRENCY,
        [_plan(c, at, reads[c.org], wave) for c in ctxs],
        return_exceptions=True,
    )
    for p in plans:
        # a nested claim is a bug to answer, never a deferral; cancellation stops the wave
        if isinstance(p, ClaimNested | asyncio.CancelledError):
            raise p
    return plans


async def _wave(ctxs: Sequence[WriteContext]) -> list[AnchorOutcome]:
    """Plan `ctxs`, then insert their plans at once with their edges and source marks;
    then mark the pages built from those whose title or text changed or that went. A
    failed shared read or insert defers the whole wave, a failed plan only its document."""
    started = time.perf_counter()
    at = naive_utc_now_ms()
    items = [c.item() for c in ctxs]
    links = LinkWave(ctxs[0].org, at)
    try:
        shared = await WaveReads.read((c.org, c.namespace, c.source_uri) for c in ctxs)
        plans = await _planned(ctxs, at, shared)
        ready = [p for p in plans if isinstance(p, RevisionPlan)]
        if any(p.read_index for p in ready):
            # noted here, in the request's context: the plans ran in tasks of their own
            note_budget_shape("anchored")
        await link_effects.plan_links(links, items, shared.marks_of(links.org))
        await anchoring.write_plans(ready, links=links.to_plan())
    except ClaimNested:
        raise
    except Exception as e:  # the effects must not fail a stored write that sent no links
        if any(c.links is not None for c in ctxs):
            raise  # a sent derived_from is in no text: the caller retries the write
        ms = _ms_since(started)
        _log_deferred([(c, e) for c in ctxs])
        return [_deferred(ms) for _ in ctxs]
    await _mark_dependants(links.org, items)
    ms = _ms_since(started)
    pairs = list(zip(ctxs, plans, strict=True))
    _log_deferred([(c, p) for c, p in pairs if isinstance(p, BaseException)])
    outcomes = [
        _recorded(c, p, ms) if isinstance(p, RevisionPlan) else _deferred(ms) for c, p in pairs
    ]
    return await _with_sources(links, items, outcomes)


async def guarded(step: Awaitable[None], ctx: WriteContext) -> bool:
    """Await a move's or a restore's carry of code state (`step`) for the document `ctx`
    stored, before its effects; whether it ran. A failure is logged and counted deferred,
    as the effects' own are, and the effects then anchor the document afresh."""
    started = time.perf_counter()
    try:
        await step
    except Exception as e:  # noqa: BLE001 — a published move or restore must not fail on the code state it carries; its effects anchor afresh
        _log_deferred([(ctx, e)])
        _deferred(_ms_since(started))
        return False
    return True


async def _mark_dependants(org: str, items: Sequence[LinkItem]) -> None:
    """The pages built from the wave's documents with a new revision or that went: their
    source marks, written in claim waves of their own."""
    try:
        effects = await link_effects.source_changes(org, items)
        if effects:
            await link_effects.write_effects(org, effects, actor=items[0].actor)
    except ClaimNested:
        raise
    except Exception as e:  # noqa: BLE001 — other pages' marks must not fail a stored write; the links leg repairs them
        log.warning("pages built from a write in %s deferred: %s", org, type(e).__name__)


def _merged(anchor: AnchorOutcome, link: LinkOutcome | None) -> AnchorOutcome:
    """The anchoring outcome with the source mark as the link plan left it."""
    if link is None:
        return anchor
    code = [r for r in anchor.marks_open if r.cause != "source"]
    return replace(
        anchor,
        marks_cleared=anchor.marks_cleared + link.marks_cleared,
        marks_open=[r for r in code if not r.section]
        + link.marks_open
        + [r for r in code if r.section],
    )


async def _with_sources(
    links: LinkWave, items: Sequence[LinkItem], outcomes: list[AnchorOutcome]
) -> list[AnchorOutcome]:
    """`outcomes` with each source part named as the caller may know of it; a failed
    naming read names each `source:unavailable` (the write is stored)."""
    merged = [_merged(o, links.outcomes.get(i.key)) for i, o in zip(items, outcomes, strict=True)]
    groups = [(i.key, o.marks_cleared) for i, o in zip(items, merged, strict=True)]
    groups += [(i.key, o.marks_open) for i, o in zip(items, merged, strict=True)]
    try:
        named = await link_effects.named(links.org, groups, links.edges)
    except Exception as e:  # noqa: BLE001 — naming sources must not fail a stored write
        log.warning("source parts of a write in %s unnamed: %s", links.org, type(e).__name__)
        named = link_effects.unnamed(groups)
    n = len(items)
    return [
        replace(o, marks_cleared=named[j], marks_open=named[n + j]) for j, o in enumerate(merged)
    ]


async def after_publish_many(ctxs: Sequence[WriteContext]) -> list[AnchorOutcome]:
    """The effects of documents a route stored (or deleted, `row` None), in waves of
    WAVE_MAX: each wave's plans are made EFFECTS_CONCURRENCY at a time and inserted
    with one insert per table. The outcomes are in the order of `ctxs`."""
    outcomes: list[AnchorOutcome] = []
    for wave in batched(ctxs, WAVE_MAX):
        outcomes += await _wave(wave)
    for ctx in ctxs:
        await _audit_new_hidden(ctx)
    return outcomes


def _unreviewed(row: DocumentRow | None) -> list[str]:
    if row is None:
        return []
    return hidden_text.new_since_review(hidden_text.row_spans(row), row.hidden_reviewed)


async def _audit_new_hidden(ctx: WriteContext) -> None:
    """`knowledge.hidden_text_new` for the hidden passages the stored row holds that no
    person reviewed and its prior did not hold unreviewed: hashes and reasons, no text.
    Only on a document a person has reviewed; never raises (`audit.emit`)."""
    row = ctx.row
    if row is None or not row.hidden_visible_by:
        return
    arrived = set(_unreviewed(row)) - set(_unreviewed(ctx.prior))
    if not arrived:
        return
    reasons = {s.reason for s in hidden_text.row_spans(row) if s.passage_sha256 in arrived}
    await audit.emit(
        "knowledge.hidden_text_new",
        org=ctx.org,
        namespace=ctx.namespace,
        actor=ctx.actor,
        subject={
            "source_uri": ctx.source_uri,
            "revision": row.revision,
            "passages": sorted(arrived),
            "reasons": sorted(reasons),
        },
    )


async def after_publish(ctx: WriteContext) -> AnchorOutcome:
    """The effects of one stored document: a wave of one."""
    return (await after_publish_many([ctx]))[0]


async def after_delete(ctx: WriteContext) -> AnchorOutcome:
    """The effects of one deleted document (`ctx.row` None)."""
    return (await after_publish_many([ctx]))[0]


async def after_delete_many(ctxs: Sequence[WriteContext]) -> list[AnchorOutcome]:
    """The effects of deleted documents (`row` None), in waves."""
    return await after_publish_many(ctxs)
