"""Placement of a mined decision (docs/architecture/decision-lineage.md, Versions and
scopes): before the extractor writes a candidate under its own key, it searches the
extractor's decisions of the candidate's scope, asks the model whether the candidate is
one of them stated again, a change to one, or a different decision, and checks the quotes
the model cites against the source. A restatement adds a lineage edge to the decision; a
change adds a version ordered by said time (the current one, or history when it was said
before the current one), or a proposal when a person or a process stands behind the
current one; a different decision is written as the extractor always writes one.

Only the extractor's own decisions are targets: another writer's decision gets no edge,
version or proposal, and costs no model call. A decision this document already holds an
edge on is skipped too, so a document mined again never restates itself. Every decision
is taken on the target read again under its review lease, which the cascade, a review and
a privacy purge take as well. Until every live server keeps one record per mined decision
with its people fields (`decision_gates.versions_ready`), every candidate is new."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final, Literal

from fastapi import HTTPException

from server.core.ch import decision_reads, own_write_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import NotFoundError, PreconditionFailedError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_decision import DecisionRecordInput
from server.memory.app import decision_gates, decision_lineage
from server.memory.app import decisions as svc
from server.memory.domain import decision_extract as dx
from server.memory.domain import decision_versions
from server.memory.domain.decision_people import People
from server.memory.domain.decision_scope import Scope, scope_value
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.decision_versions import VersionStamp
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, MemoryKey, Quote
from server.memory.domain.trust import row_content_sha256
from server.memory.store import (
    Identity,
    MemoryRow,
    WriterRecord,
    active_decision_records,
    decision_proposals,
    decision_sources,
    get_by_key,
    live_writer_record,
    memory_rows_by_identity_keys,
)
from server.memory.store.decision_proposals import Proposal
from server.observability.metrics import record_decision_lineage

log = logging.getLogger(__name__)

# not a setting: the extractor's decisions one candidate is compared with
LINEAGE_CANDIDATES: Final = 5
EXTRACTOR_IDENTITY: Final = (EXTRACTOR_AGENT, "-", "-")
# The edge states that support a version: a live source, or one a removal kept.
SUPPORTING: Final = ("live", "kept")

PlacedKind = Literal["new", "restated", "current", "history", "proposal", "deferred"]
# (system prompt, user prompt) -> the model's reply text, or None when the call was lost.
Classify = Callable[[str, str], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class Placed:
    """What a candidate became: `new` (the caller writes it under its own key),
    `restated` (an edge on `key`), `current` or `history` (a version of `key`),
    `proposal` (a change to `key` waiting for a reviewer) or `deferred` (left for the
    source's next mining: the target moved or its lease was busy)."""

    kind: PlacedKind
    key: str = ""


@dataclass(frozen=True, slots=True)
class PlaceContext:
    """The mined source a candidate comes from and how the placement reaches the model."""

    org: str
    scope: Scope
    doc_namespace: str
    source_uri: str
    section: str
    doc_revision: int
    doc_metadata: Mapping[str, Any]
    doc_user_id: str  # the source document's writer
    item_time: datetime | None
    texts: Sequence[str]  # the window the candidate was read from: quotes are found here
    cited: Collection[str]  # the keys this document holds an edge on, in any state
    classify: Classify
    widened: bool  # every live server serves the email and issue origins


@dataclass(frozen=True, slots=True)
class _Found:
    key: str
    memory_id: str
    statement: str
    similarity: float


@dataclass(frozen=True, slots=True)
class _Target:
    """A found decision read again under its lease."""

    row: MemoryRow
    writer: WriterRecord
    record: dict[str, Any]
    record_id: str
    stamp: VersionStamp
    edges: list[LineageEdge]
    frozen: bool

    @property
    def key(self) -> str:
        return self.row.memory_key

    @property
    def memory_key(self) -> MemoryKey:
        return decision_lineage.memory_key_of(self.row)


def statement_of(inp: DecisionRecordInput) -> str:
    """The candidate as the lineage check reads it, as a stored decision reads."""
    return dx.stored_statement(
        {
            "scenario": inp.scenario,
            "outcome": inp.outcome,
            "reasoning": inp.reasoning,
            "alternatives": inp.alternatives,
        }
    )


async def place_candidate(
    ctx: PlaceContext,
    inp: DecisionRecordInput,
    quotes: tuple[Quote, ...],
    people: People | None,
) -> Placed:
    """Place the candidate `inp` (its located `quotes`, outcome first, and the `people`
    the extractor checked against them) among the extractor's decisions of its scope."""
    if not await decision_gates.versions_ready():
        return Placed("new")
    found = await _search(ctx, inp)
    if not found:
        return _counted(Placed("new"))
    verdict = await _classify(ctx, inp, quotes, found)
    if verdict == "lost":
        return _counted(Placed("deferred"))
    if verdict is None:
        return _counted(Placed("new"))
    kind, hit = verdict
    said = as_aware_utc(_said(quotes, ctx.item_time))
    from server.memory.app.decision_review import review_lease

    async with review_lease(ctx.org, hit.memory_id):
        for _attempt in range(2):
            target = await _reread(ctx, hit)
            if target is None:
                return _counted(Placed("deferred", hit.key))
            if kind == "same":
                await _add_edge(ctx, target, quotes, said, "restates", target.record_id)
                return _counted(Placed("restated", target.key))
            where = decision_versions.place(
                target.stamp, VersionStamp("", said, utc_now()), frozen=target.frozen
            )
            if where == "proposal":
                pid = await _propose(ctx, target, inp, people, said, quotes)
                await _add_edge(ctx, target, quotes, said, "changes", pid)
                return _counted(Placed("proposal", target.key))
            rid = await _write_version(target, inp, people, said, history=where == "history")
            if rid is not None:
                await _add_edge(ctx, target, quotes, said, "changes", rid)
                return _counted(Placed(where, target.key))
    return _counted(Placed("deferred", hit.key))


def _said(quotes: Sequence[Quote], item_time: datetime | None) -> datetime:
    """When the candidate was said: the latest of its quotes' times, else the item time,
    else now."""
    times = [q.said_at for q in quotes if q.said_at is not None]
    return max(times, default=None) or item_time or utc_now()


def _counted(placed: Placed) -> Placed:
    record_decision_lineage("version" if placed.kind == "current" else placed.kind)
    return placed


async def _search(ctx: PlaceContext, inp: DecisionRecordInput) -> list[_Found]:
    """The extractor's decisions of the candidate's scope that may be it, most similar
    first: the row under the candidate's own key, then the closest by meaning. A key
    this document holds an edge on is left out."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import handle_memory_search
    from server.memory.domain.request_repo import without_request_repo

    ns = ctx.scope.store
    own = svc.decision_key(inp.category, inp.scenario)
    query = memory_value(
        {
            "scenario": inp.scenario,
            "outcome": inp.outcome,
            "reasoning": inp.reasoning,
            "alternatives": inp.alternatives,
        },
        proposed=inp.stage == "proposed",
    )
    with without_request_repo():
        res = await handle_memory_search(
            MemorySearchInput(
                org=ctx.org,
                namespace=ns,
                agent=EXTRACTOR_AGENT,
                query=query,
                top_k=LINEAGE_CANDIDATES,
                memory_type="decision",
                namespace_scope="this",
                auto_touch=False,
                # Cosine alone: the model call that follows judges, and the run pays for
                # no rerank or HyDE.
                search_mode="semantic",
                rerank="none",
                hyde=False,
                retrieval_budget="fast",
            )
        )
    similarity = {own: 1.0}
    for h in res.results:
        similarity.setdefault(h.memory_key, h.similarity)
    keys = [k for k in similarity if k not in ctx.cited][: LINEAGE_CANDIDATES + 1]
    if not keys:
        return []
    recs = {
        r.memory_key: r
        for r in await active_decision_records(ctx.org, ns, keys)
        if r.identity == EXTRACTOR_IDENTITY
        and scope_value(svc.parse_record_json(r.record_json)) == ctx.scope.value
    }
    rows = await memory_rows_by_identity_keys(
        [(ctx.org, ns, *EXTRACTOR_IDENTITY, k) for k in recs], sequential=True
    )
    found = [
        _Found(k, str(row.memory_id), dx.stored_statement(svc.parse_record_json(r.record_json)), s)
        for k, s in similarity.items()
        if (r := recs.get(k)) is not None
        and (row := rows.get((ctx.org, ns, *EXTRACTOR_IDENTITY, k))) is not None
    ]
    return sorted(found, key=lambda f: f.similarity, reverse=True)


async def _classify(
    ctx: PlaceContext,
    inp: DecisionRecordInput,
    quotes: Sequence[Quote],
    found: Sequence[_Found],
) -> tuple[Literal["same", "changes"], _Found] | Literal["lost"] | None:
    """The one model call over the found decisions: the most similar one the reply names
    `same` or `changes` with every quote found in the source window, with its verdict;
    None when there is none (the candidate is new); "lost" when the call or its reply was
    lost, which leaves the candidate for the next mining."""
    from server.llm.json_text import strip_code_fence

    user = dx.lineage_prompt(
        statement_of(inp), [q.text for q in quotes], [(f.key, f.statement) for f in found]
    )
    reply = await ctx.classify(dx.LINEAGE_SYSTEM, user)
    verdicts = (
        None if reply is None else dx.parse_lineage(strip_code_fence(reply), [f.key for f in found])
    )
    if verdicts is None:
        return "lost"
    by_key = {v.key: v for v in verdicts}
    for f in found:
        v = by_key.get(f.key)
        if v is None or v.kind == "different":
            continue
        if all(dx.find_span(q, ctx.texts) for q in v.quotes):
            return v.kind, f
    return None


async def _reread(ctx: PlaceContext, hit: _Found) -> _Target | None:
    """The found decision read again under its lease: its row (the one the search found),
    its live record, its edges and who wrote its current text; None when it is gone,
    moved to another row or no longer the extractor's."""
    ns = ctx.scope.store
    agent, user_id, session_id = EXTRACTOR_IDENTITY
    ident = Identity(org=ctx.org, namespace=ns, agent=agent, user_id=user_id, session_id=session_id)
    with decision_reads(), own_write_reads():
        writer = await live_writer_record(ctx.org, ns, hit.key)
        if (
            writer is None
            or (writer.agent, writer.user_id, writer.session_id) != EXTRACTOR_IDENTITY
        ):
            return None
        row = await get_by_key(ident, hit.key, scope=WHOLE_NAMESPACE, fresh=True, strong=True)
        if row is None or str(row.memory_id) != hit.memory_id:
            return None
        rec = next(
            (
                r
                for r in await active_decision_records(ctx.org, ns, [hit.key])
                if r.identity == EXTRACTOR_IDENTITY
            ),
            None,
        )
        if rec is None:
            return None
        mkey = decision_lineage.memory_key_of(row)
        edges = (await decision_sources.edges_of_decisions(ctx.org, [mkey])).get(mkey, [])
        authors = await decision_sources.content_authors(
            ctx.org, ns, [(hit.key, row_content_sha256(row))]
        )
    record = svc.parse_record_json(rec.record_json)
    return _Target(
        row=row,
        writer=writer,
        record=record,
        record_id=str(rec.record_id),
        stamp=VersionStamp(
            str(rec.record_id), as_aware_utc(rec.valid_at), as_aware_utc(rec.created_at)
        ),
        edges=[e for e in edges if e.state != "deleted"],
        frozen=_frozen(row, record, edges, authors.get(hit.key)),
    )


def _frozen(
    row: MemoryRow, record: Mapping[str, Any], edges: Sequence[LineageEdge], author: str | None
) -> bool:
    """A person or a process stands behind the decision's current version: pinned,
    attested, edited, its outcome recorded or restored by a person; a decision whose
    content author was not read counts as one."""
    if author is None or svc.has_outcome(dict(record)):
        return True
    kept = next((e for e in edges if e.memory_id == row.memory_id and e.kept_by), None)
    return decision_lineage.frozen_by(row, kept, content_author=author) != ""


async def _write_version(
    target: _Target,
    inp: DecisionRecordInput,
    people: People | None,
    said: datetime,
    *,
    history: bool,
) -> str | None:
    """The version written over the target as read; None when a writer outside the lease
    moved the decision since (the caller reads it again once)."""
    from server.memory.app.decision import write_version

    if not history:
        # The edges that name no version support the active one, which this write
        # replaces: they name it from now on.
        await decision_sources.pin_edges(target.row.org, target.edges, target.record_id)
    try:
        return await write_version(
            target.row, target.writer, inp, people, said_at=said, history=history
        )
    except HTTPException as e:
        if e.status_code != 409:
            raise
    except (PreconditionFailedError, NotFoundError):
        pass
    return None


async def _propose(
    ctx: PlaceContext,
    target: _Target,
    inp: DecisionRecordInput,
    people: People | None,
    said: datetime,
    quotes: tuple[Quote, ...],
) -> str:
    """Store the change as a proposal over the target's current version: pending when it
    was said after every pending proposal of the key (ingest time breaking a tie), which
    then turn `superseded`, else `superseded` at once. Answers its id."""
    from server.memory.app.decision import version_payload

    org, ns, key = ctx.org, target.memory_key[0], target.key
    with decision_reads(), own_write_reads():
        pending = [
            p
            for p in (await decision_proposals.pending_of(org, ns, [key])).get(key, [])
            if p.key == target.memory_key
        ]
    now = utc_now()
    later = [
        p for p in pending if (as_aware_utc(p.said_at), as_aware_utc(p.created_at)) > (said, now)
    ]
    proposal = Proposal(
        key=target.memory_key,
        proposal_id=str(uuid.uuid4()),
        base_record_id=target.record_id,
        record_json=json.dumps(
            version_payload(inp, people, target.record, said_at=said), sort_keys=True, default=str
        ),
        said_at=said,
        doc_namespace=ctx.doc_namespace,
        source_uri=ctx.source_uri,
        doc_user_id=ctx.doc_user_id,
        quotes=quotes,
        state="superseded" if later else "pending",
        decided_by="",
        decided_at=None,
        created_at=now,
        version=0,
    )
    await decision_proposals.insert(org, proposal)
    if not later:
        for p in pending:
            await decision_proposals.set_state(org, p, "superseded")
    return proposal.proposal_id


async def _add_edge(
    ctx: PlaceContext,
    target: _Target,
    quotes: tuple[Quote, ...],
    said: datetime,
    stance: str,
    record_id: str,
) -> None:
    """This document's edge on the target, supporting `record_id`, then the key's lineage
    folded to `memory_decision_lineage_max_sources` unfolded edges."""
    from server.settings import settings

    tagged = tuple(replace(q, record_id=record_id) for q in quotes)
    fresh = decision_lineage.fresh_edge(
        ctx.org,
        target.row,
        doc_namespace=ctx.doc_namespace,
        source_uri=ctx.source_uri,
        section=ctx.section,
        doc_revision=ctx.doc_revision,
        doc_metadata=ctx.doc_metadata,
        quotes=tagged,
        check_flags=(),
        widened=ctx.widened,
    )
    edge = replace(
        fresh,
        doc_user_id=ctx.doc_user_id,
        said_at=said,
        speaker=tagged[0].speaker if tagged else "",
        record_ids=(record_id,),
        scope=ctx.scope.value,
        stance=stance,
    )
    await decision_lineage.record_mined(ctx.org, [(target.row, edge)])
    with own_write_reads():
        edges = (await decision_sources.edges_of_decisions(ctx.org, [target.memory_key])).get(
            target.memory_key, []
        )
    cap = settings.memory_decision_lineage_max_sources
    _kept, folding = decision_versions.fold([e for e in edges if e.state in SUPPORTING], cap)
    if folding:
        await decision_sources.fold_edges(ctx.org, folding)


__all__ = [
    "LINEAGE_CANDIDATES",
    "PlaceContext",
    "Placed",
    "place_candidate",
    "statement_of",
]
