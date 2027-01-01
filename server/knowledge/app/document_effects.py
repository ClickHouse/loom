"""What a published document write does beside storing the document.

Every route that publishes or deletes a document calls one of these, inside its claim,
right after the insert: the document's sections and anchors are recorded
(`anchoring`), with the sources it names, the documents it replaces and its source mark
(`link_effects`); its owned links and aliases are derived or retracted
(`item_links_write`); the pages built from it are marked when its title or text changed
or it went, the documents it newly replaces have their marks closed, a hidden passage
that arrived after a person's review is audited, and the drafts the new head overtook
are stored `outdated` (`drafts`). A multi-document route hands its documents over at once;
they are planned a few at a time over one read of their parse records and open marks,
and inserted in waves, one insert per table a wave. A write over a deleted document its
writer is not served first ends what that document left at the address
(`end_left_behind`).

The effects never fail a write that was stored: a failure is logged and counted, the
document answers no anchor warnings, and its parse record stays behind its text until
the next parse. The one exception is a write that sent `derived_from` or `replaces`: the
list is in no text a later parse could read it from, so a failure to write its own edges
fails the call, which the caller retries.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import batched
from typing import Final

from server.auth.context import uncounted_apart
from server.core import audit_label, naming
from server.core.background import bounded_gather
from server.core.datetimes import naive_utc_now_ms
from server.core.diagnostics import log_apart
from server.core.shielded import finish_cleanup
from server.knowledge.api.models_anchors import (
    AnchorWarningOut,
    DecisionWarningOut,
    LinkWarningOut,
)
from server.knowledge.app import (
    anchor_views,
    anchoring,
    client_channel,
    code_readers,
    decision_links,
    drafts,
    item_links_write,
    link_effects,
    mark_writes,
    mirror_access_sets,
)
from server.knowledge.app.anchoring import AnchorOutcome, RevisionPlan, WaveReads, WriterReads
from server.knowledge.app.link_effects import (
    DocKey,
    Effect,
    InertEdges,
    LinkItem,
    LinkOutcome,
    LinkWave,
)
from server.knowledge.app.link_targets import LinkPlan
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.app.source_claims import ClaimNested
from server.knowledge.domain import hidden_text
from server.knowledge.domain.decision_links import FM_KEY as DECISIONS_KEY
from server.knowledge.store import document_links, document_parses
from server.knowledge.store.document_links import LinkRow
from server.knowledge.store.document_marks import DocIdentity
from server.knowledge.store.document_parses import ParseRow
from server.knowledge.store.documents import DocumentInsertRow, DocumentRow, row_of
from server.memory.app.labels import unserved_apart
from server.observability import audit
from server.observability.budget_shape import note_budget_shape
from server.observability.metrics import record_document_anchoring

log = logging.getLogger("loom.knowledge.document_effects")
# A failed take-back over a document its writer is not served, the whole line where the
# request's diagnostics withhold lines: no error, whose type can tell what the rows are.
_TAKE_BACK_FAILED = "what a write over a hidden document ended stays"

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
    # the write's resolved `derived_from` and `replaces` (`link_targets.resolve`); None:
    # neither sent
    links: LinkPlan | None = None
    # what the write does to the edges a deleted `prior` left live and inert
    inert_edges: InertEdges = "end"
    # a draft's publish: the draft it made live, the commit its dry run anchored each code
    # namespace at, and the (mark, part) pairs that dry run closed (None for any other write)
    published_draft_id: str = ""
    anchor_at: Mapping[str, str] | None = None
    draft_clears: frozenset[tuple[str, str]] | None = None
    # the `keys` digest of the source profile whose key outputs keyed the stored chunks
    # (`key_outputs.keyed`; '' for new chunks no key output keyed), which the derive
    # stamps on the item's record; None for a write that stored no new chunks, whose
    # record keeps its part
    keys_digest: str | None = None
    # whether the route answers its caller the write's marks (`AnchorOutcome`): False for
    # a route that answers none, whose wave reads the open marks without their episodes
    # (`WaveReads.read`)
    answers: bool = True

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
        published_draft_id: str = "",
        anchor_at: Mapping[str, str] | None = None,
        draft_clears: frozenset[tuple[str, str]] | None = None,
        keys_digest: str | None = None,
        answers: bool = True,
    ) -> WriteContext:
        """A route's published `row`, written over `prior`."""
        # not served: the published row the write's effects run on
        org, ns, uri = row["org"], row["namespace"], row["source_uri"]
        return cls(
            org,
            ns,
            uri,
            route,
            actor,
            prior,
            row_of(row),
            client_channel,
            links,
            inert_edges,
            published_draft_id,
            anchor_at,
            draft_clears,
            keys_digest,
            answers,
        )

    def item(self, plan: RevisionPlan | None) -> LinkItem:
        """The write as `plan_links` sees it, with the frontmatter replaces its anchoring
        `plan` parsed (None: the plan failed, and the stored ones stay)."""
        channel = client_channel.resolve(self.client_channel, actor=self.actor)
        key = (self.namespace, self.source_uri)
        return LinkItem(
            key,
            self.prior,
            self.row,
            self.links,
            self.actor,
            channel,
            self.inert_edges,
            fm_links=plan.fm_links if plan is not None else None,
            previous_fm_links=plan.previous_fm_links if plan is not None else None,
            older_record=plan is not None and plan.older_record,
            fm_decisions=plan.fm_decisions if plan is not None else None,
            previous_decisions=plan is not None and plan.previous_decisions,
            verified=plan.verified if plan is not None else frozenset(),
        )

    @classmethod
    def deleted(
        cls, prior: DocumentRow, *, route: str, actor: str, answers: bool = True
    ) -> WriteContext:
        """A route's tombstone over the live `prior`."""
        return cls(
            prior.org, prior.namespace, prior.source_uri, route, actor, prior, None, answers=answers
        )


def warnings_out(outcome: AnchorOutcome) -> list[AnchorWarningOut]:
    """A write's anchor warnings as its answer carries them, each with its sentence."""
    return [anchor_views.warning_out(w) for w in outcome.warnings]


def link_warnings_out(outcome: AnchorOutcome) -> list[LinkWarningOut]:
    """A write's frontmatter `replaces` stored but not linked, each with its sentence."""
    return [
        anchor_views.link_warning_out(w) for w in outcome.link_warnings if w.key != DECISIONS_KEY
    ]


async def decision_warnings_out(
    outcome: AnchorOutcome, *, org: str, namespace: str, loom_held: bool
) -> list[DecisionWarningOut]:
    """A write's `decisions:` entries stored but not linked, or still linked to a decision
    that left, each worded for its writer; none when the effects were deferred."""
    if outcome.deferred:
        return []
    return await decision_links.decision_warnings_out(
        org,
        namespace,
        loom_held=loom_held,
        warnings=outcome.link_warnings,
        hints=outcome.decision_hints,
        open_mark=outcome.decision_mark,
    )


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
        anchor_at=ctx.anchor_at,
        draft_clears=ctx.draft_clears,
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
    reads = {org: code_readers.request_reads(org) for org in {c.org for c in ctxs}}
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
    """Plan `ctxs`, then insert their plans at once with their edges and source marks; then
    mark the pages built from those whose title or text changed or that went, and close the
    marks of the documents they newly replace. A failed shared read or insert defers the
    whole wave, a failed plan only its document. Each answer names only the open marks its
    request is served; a wave none of whose writes answers its caller reads none of their
    episodes. A wave that holds a document stored in a derived shadow runs its reads, plans
    and insert apart from the request (`context.uncounted_apart`), over copies of the
    request's memos: a shadow address holds in turn the documents of label sets the caller
    may not read, whose open marks the read returns, which decide what the plans read
    (anchor rows, whether a live document replaces one, episode labels) and whose closes,
    with the labels they read, the plans write, so none of it may add to the request's
    counted work. A check it could not verify there still marks the answer the server's."""
    started = time.perf_counter()
    at = naive_utc_now_ms()
    links = LinkWave(ctxs[0].org, at)
    await _outdate_drafts(ctxs, at)
    plans: list[RevisionPlan | BaseException] = []
    try:
        work = _planned_wave(ctxs, at, links, plans)
        shadow = any(naming.is_shadow(c.namespace) for c in ctxs)
        shared, items = await (uncounted_apart(work, _APART) if shadow else work)
    except ClaimNested:
        raise
    except Exception as e:  # the effects must not fail a stored write that sent no links
        if any(c.links is not None for c in ctxs):
            raise  # a sent derived_from or replaces is in no text: the caller retries
        ms = _ms_since(started)
        _log_deferred([(c, e) for c in ctxs])
        return [_deferred(ms) for _ in ctxs]
    finally:
        if any(isinstance(p, RevisionPlan) and p.read_index for p in plans):
            # noted here, in the request's context, outside the wave run apart: the plans
            # ran in tasks of their own
            note_budget_shape("anchored")
    await _write_effects(links.org, items, links.effects)
    ms = _ms_since(started)
    pairs = list(zip(ctxs, plans, strict=True))
    _log_deferred([(c, p) for c, p in pairs if isinstance(p, BaseException)])
    outcomes = [
        _recorded(c, p, ms) if isinstance(p, RevisionPlan) else _deferred(ms) for c, p in pairs
    ]
    return await _with_sources(links, items, outcomes, shared)


async def _planned_wave(
    ctxs: Sequence[WriteContext],
    at: datetime,
    links: LinkWave,
    plans: list[RevisionPlan | BaseException],
) -> tuple[WaveReads, list[LinkItem]]:
    """The wave's shared reads, the plan of each of `ctxs`, kept in `plans` as soon as
    they are made, and their insert with `links`, the edges and source marks planned over
    them; the reads and the items, which its effects and answers take."""
    shared = await WaveReads.read(
        ((c.org, c.namespace, c.source_uri) for c in ctxs),
        answers=any(c.answers for c in ctxs),
    )
    plans[:] = await _planned(ctxs, at, shared)
    items = [
        c.item(p if isinstance(p, RevisionPlan) else None) for c, p in zip(ctxs, plans, strict=True)
    ]
    await link_effects.plan_links(
        links,
        items,
        shared.marks_of(links.org),
        links_open=shared.links_open,
        foreign=shared.foreign,
    )
    ready = [_warned(p, links.outcomes.get(i.key)) for i, p in zip(items, plans, strict=True)]
    await anchoring.write_plans([p for p in ready if p is not None], links=links.to_plan())
    return shared, items


# The name under which every document wave of a request run apart, and the effects of
# each of its waves on other documents, keep the request's memos apart
# (`context.uncounted_apart`): none of them counts, so they share one set.
_APART: Final = "knowledge.document_wave"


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


def _warned(plan: RevisionPlan | BaseException, link: LinkOutcome | None) -> RevisionPlan | None:
    """A ready plan whose parse record holds its frontmatter replaces not linked."""
    if not isinstance(plan, RevisionPlan):
        return None
    return plan.with_link_warnings(link.link_warnings) if link is not None else plan


async def _write_effects(
    org: str, items: Sequence[LinkItem], replacing: Mapping[DocKey, Sequence[Effect]]
) -> None:
    """The effects on other documents: the source marks of the pages built from the wave's
    documents with a new revision or that went, and the marks the wave's new replaces
    edges close, written in claim waves of their own, apart from the request
    (`context.uncounted_apart`) under the name its document waves share. The reverse read
    returns the edges of every page built from the wave's documents, in any namespace and
    any derived shadow, and each effect wave reads the replaces edges naming its documents
    whatever declares them, so what the waves read, claim, write and leave to the
    reconcile includes documents the caller may not read: none of it adds to the
    request's counted work or leaves a fact in its memos. A check it could not verify
    still marks the answer the server's."""
    try:
        await uncounted_apart(_effects_on_others(org, items, replacing), _APART)
    except ClaimNested:
        raise
    except Exception as e:  # noqa: BLE001 — other documents' marks must not fail a stored write; the links leg repairs them
        log.warning("documents linked from a write in %s deferred: %s", org, type(e).__name__)


async def _effects_on_others(
    org: str, items: Sequence[LinkItem], replacing: Mapping[DocKey, Sequence[Effect]]
) -> None:
    effects: dict[DocKey, list[Effect]] = {k: list(v) for k, v in replacing.items()}
    for k, found in (await link_effects.source_changes(org, items)).items():
        effects.setdefault(k, []).extend(found)
    if effects:
        await link_effects.write_effects(org, effects, actor=items[0].actor, judged=True)


def _merged(anchor: AnchorOutcome, link: LinkOutcome | None) -> AnchorOutcome:
    """The anchoring outcome with the source and decision marks and the links as the link
    plan left them."""
    if link is None:
        return anchor
    code = [r for r in anchor.marks_open if r.cause == "code"]
    return replace(
        anchor,
        marks_cleared=anchor.marks_cleared + link.marks_cleared,
        marks_open=[r for r in code if not r.section]
        + link.marks_open
        + [r for r in code if r.section],
        link_warnings=link.link_warnings,
        links_changed=link.changed,
        decision_hints=link.decision_hints,
        decision_mark=link.decision_mark,
    )


async def _with_sources(
    links: LinkWave, items: Sequence[LinkItem], outcomes: list[AnchorOutcome], wave: WaveReads
) -> list[AnchorOutcome]:
    """`outcomes` with no open mark the request is not served (`WaveReads.unserved_of`),
    which the plans settled with the rest, and each source part named as the caller may
    know of it; a failed naming read names each `source:unavailable` (the write is
    stored)."""
    merged = [
        _merged(o, links.outcomes.get(i.key)).without(wave.unserved_of(links.org, *i.key))
        for i, o in zip(items, outcomes, strict=True)
    ]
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


def _written(c: WriteContext) -> drafts.Written:
    """`c`'s document as outdating its drafts reads it."""
    return drafts.Written(
        c.org, c.namespace, c.source_uri, drafts.live_of(c.row), c.published_draft_id
    )


async def _outdate_drafts(ctxs: Sequence[WriteContext], at: datetime) -> None:
    """The drafts of the wave's documents that the new heads overtook, stored `outdated`
    (`drafts.outdate_after`). Best effort: a draft missed reads outdated anyway."""
    try:
        await drafts.outdate_after([_written(c) for c in ctxs], at=at)
    except Exception as e:  # noqa: BLE001 — a published write must not fail on its drafts; each reads outdated anyway
        log.warning("drafts not outdated: %s", type(e).__name__)


async def after_publish_many(ctxs: Sequence[WriteContext]) -> list[AnchorOutcome]:
    """The effects of documents a route stored (or deleted, `row` None), in waves of
    WAVE_MAX: each wave's plans are made EFFECTS_CONCURRENCY at a time and inserted
    with one insert per table. The outcomes are in the order of `ctxs`. A mirror
    document whose list changed and whose text did not keeps its chunks, whose copy rows
    move to its new access set (`mirror_access_sets.after_lists`)."""
    outcomes: list[AnchorOutcome] = []
    for wave in batched(ctxs, WAVE_MAX):
        outcomes += await _wave(wave)
        # Inside the route's claim, so two derives of one document never interleave.
        await item_links_write.on_wave(wave)
    await mirror_access_sets.after_lists(ctxs)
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
            **audit_label.subject_field(row),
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


@dataclass(frozen=True)
class EndedLineage:
    """What of `end_left_behind`'s writes is taken back (`take_back`) when the write stores
    nothing: the derived_from edges it ended, which a delete leaves live and inert for a
    restore, and, once their insert succeeded, the parse records it stored as ones no parse
    carries on from, each with the document version it held. A failed end takes back the
    edges alone: its records are as they were, or marked by an insert it saw fail, which
    may have landed. A write whose row is known not to have landed takes back both. The
    rest of what it ended is the delete's own effects, which stay."""

    edges: tuple[LinkRow, ...] = ()
    records: tuple[tuple[ParseRow, int], ...] = ()

    def __bool__(self) -> bool:
        return bool(self.edges) or bool(self.records)

    def without(self, source_uris: Collection[str]) -> EndedLineage:
        """These edges and records but those of the documents at `source_uris`."""
        return EndedLineage(
            tuple(e for e in self.edges if e["source_uri"] not in source_uris),
            tuple(r for r in self.records if r[0]["source_uri"] not in source_uris),
        )

    async def take_back(self) -> None:
        """Each edge live again, a version above the one the end wrote, with its identity
        and actor, and each record one its document's next parse carries on from again
        (`document_parses.carried_again`), as private work apart from the request
        (`labels.unserved_apart`), as the end ran. A failure is logged for the operator
        from no request (`diagnostics.log_apart`), as `_TAKE_BACK_FAILED` with the error's
        type, or that text alone where the request's diagnostics withhold lines, and leaves
        them as the end wrote them: the caller answers its own failure, which a write at an
        address with no hidden document answers too. Its callers start it only when it
        holds either."""
        live = [document_links.link_row(e, tombstoned_at=None) for e in self.edges]
        at = naive_utc_now_ms()
        parses = [document_parses.carried_again(m, v, at=at) for m, v in self.records]
        try:
            with unserved_apart():
                await mark_writes.write_wave(WavePlan(links=live, parses=parses))
        except Exception as e:  # noqa: BLE001 — the write's own failure is what its caller answers
            log_apart(
                log,
                logging.WARNING,
                _TAKE_BACK_FAILED,
                "%s: %s",
                _TAKE_BACK_FAILED,
                type(e).__name__,
            )


async def end_left_behind(priors: Sequence[DocumentRow], *, actor: str) -> EndedLineage:
    """End what each of `priors`, deleted documents of one org their writer is not
    served, left at its address, under the addresses' claims, which the caller holds,
    right before that writer's rows are stored there (`writes.commit_text`, a bulk
    write's batch): its delete's effects again, which a delete whose effects were deferred
    or are still to publish has not written (its open drafts outdated, its live anchors
    tombstoned, its open marks closed, its replaces and rests_on edges ended), and its
    derived_from edges, which a delete leaves live and inert for a restore. Its parse
    record is stored as one no later parse carries on from (`document_parses.left_behind`),
    so whatever anchors the new document (the write's effects, a retry's, the reconcile's
    once a row still to publish is published) reads none and writes past it. The new
    documents then hold none of their edges, marks or section keys, and a write's own
    outdating finds none of their drafts (`_outdate_drafts`). One wave ends them all: one
    outdating of their drafts, one read of their parse records and open marks, their plans
    made a few at a time, one plan of their edges and one insert per table. Each version
    keeps its document's identity and names `actor`. It runs as private work apart from
    the request (`labels.unserved_apart`): its statements count in no figure of the
    request, its spans and metrics are not recorded, the request's memos it reads and fills
    are copies, its notes reach no `degraded`, and its lines are logged once it ends from
    no request, so a write at an address with no such document counts, notes and logs the
    same. Its wave answers no one: it closes every open mark each of `priors` left, those
    its writer is not served too, and reads no episode beside them. Any failure raises:
    nothing is stored over state a new document would take, or whose cost the request would
    count, and the derived_from edges it may have ended are taken back
    (`EndedLineage.take_back`). The markers go in on their own, once the rest of the wave
    is in, as a parse record lands last: a failure before them leaves each record
    as it was, live when its delete's effects never ran, so the reconcile still runs them;
    one that may have stored them leaves them marked. Returns those edges and, once their
    insert succeeded, those records, which rows known not to have landed take back."""
    ctxs = [
        replace(
            WriteContext.deleted(prior, route="knowledge.delete", actor=actor, answers=False),
            links=LinkPlan(derived_from=()),  # names no source: every derived_from edge ends
        )
        for prior in priors
    ]
    if not ctxs:
        return EndedLineage()
    at = naive_utc_now_ms()
    with unserved_apart():
        # Not best effort, as the wave's is: a draft left open would cost the write's own
        # outdating a read and an insert. A draft it stores outdated already reads so: its
        # document is deleted.
        await drafts.outdate_after([_written(c) for c in ctxs], at=at)
        address = [(c.org, c.namespace, c.source_uri) for c in ctxs]
        wave = await WaveReads.read(address, answers=False)
        plans = await bounded_gather(EFFECTS_CONCURRENCY, [_plan(c, at, None, wave) for c in ctxs])
        # The markers the end stores, each with the document version its record held.
        records = tuple(
            (document_parses.left_behind(rec, at, actor=actor), rec["doc_version"])
            for c in ctxs
            if (rec := wave.record(c.org, c.namespace, c.source_uri)) is not None
        )
        if records:  # stored on their own, once the rest is in
            plans = [replace(p, parse=None) for p in plans]
        links = LinkWave(ctxs[0].org, at)
        # No open mark: the delete plans close them, as a delete's own effects do.
        await link_effects.plan_links(
            links,
            [c.item(p) for c, p in zip(ctxs, plans, strict=True)],
            {},
            links_open=wave.links_open,
            foreign=wave.foreign,
        )
        edges = links.to_plan()
    ended = EndedLineage(
        tuple(r for r in edges.links if r["kind"] == "derived_from" and r["tombstoned_at"])
    )
    try:
        with unserved_apart():
            await anchoring.write_plans(plans, links=edges)
            if records:
                await document_parses.insert([marker for marker, _ in records])
                ended = replace(ended, records=records)
    except BaseException:  # re-raised: the write stores nothing, so the edges come back
        if ended.edges:  # never a record: they are taken only once their insert succeeded
            # Holding the claim until they are back, however often the request is cancelled.
            await finish_cleanup(ended.take_back(), name="knowledge.end_left_behind")
        raise
    return ended
