"""What the decision cascade does to one key once `lineage.decide` gave its verdict
(docs/architecture/decision-lineage.md, "Acting"): retire, keep, judge, revive, release
or drop it, and for a privacy removal the two phases of its delete, a provider's terms
first purging the rows any writer derived from the decision ("Terms causes"). A served
decision some of whose documents a removal took is judged version by version first
(`act_versions`, "A removal, version by version"). Called by
`decision_cascade.cascade_namespace` for one batch of keys of one namespace.

Every edge write passes the edges as the batch read them, versions included, and lands
only while the stored edge is still at that version: a write that answers fewer edges
than it was given leaves the key, and the next pass decides on what is stored. A retire
tombstones with no content refusal, so a document restored later can be mined again."""

from __future__ import annotations

import contextlib
import logging
from collections import Counter, defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple

from fastapi import HTTPException

from server.core import audit_label, governance_journal
from server.core.ch import decision_reads, own_write_reads, sequential_reads
from server.core.datetimes import as_aware_utc, to_naive_utc, to_naive_utc_second
from server.core.errors import OverloadedError, PreconditionFailedError
from server.core.naming import key_names
from server.core.vectors.index.domain import PURGE_DUE_BY
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.removals import PRIVACY_CAUSES, TERMS_CAUSES
from server.memory.api.models_crud import MemoryRestoreOutput
from server.memory.api.models_lifecycle import MemoryDemoteInput
from server.memory.app import (
    decision_current,
    decision_gates,
    decision_lineage,
    decision_lineage_links,
    decision_purge,
    decision_rederive,
    decision_versions_read,
    promote,
    webhooks,
)
from server.memory.app.decision_review import review_lease
from server.memory.domain import lock, protection
from server.memory.domain.decision_removal import (
    DocRef,
    VersionPlan,
    decide_versions,
)
from server.memory.domain.decision_schema import windowed
from server.memory.domain.decision_versions import VersionRead, tagged
from server.memory.domain.delete_marks import (
    cascade_privacy_trace,
    cascade_trace,
    is_cascade,
    is_cascade_privacy,
)
from server.memory.domain.lineage import (
    CASCADE_ACTOR,
    DOCUMENT_RESTORE,
    EXTRACTOR_ACTORS,
    EXTRACTOR_AGENT,
    EXTRACTOR_WRITER,
    MARKABLE_STATES,
    ORPHANED_CAUSE,
    RESTORED,
    EdgeView,
    HeadView,
    LineageEdge,
    MemoryKey,
    Verdict,
    decide,
    earlier_edges,
    is_pr_address,
    orphan_marked,
    own_edges,
    privacy_marked,
    restore_edge,
    restore_marked,
)
from server.memory.domain.promotion_source import promotion_keys
from server.memory.domain.proposal_review import other_name
from server.memory.domain.provenance import pipeline_actor
from server.memory.domain.review_state import live_reviews
from server.memory.domain.trust import row_content_sha256
from server.memory.domain.upstream import Edge, counted
from server.memory.domain.webhook_events import memory_change
from server.memory.store import (
    MemoryRow,
    decision_reviews,
    memory_rows_by_identity_keys,
    operator_edges,
    records,
    version_over,
)
from server.memory.store import decision_sources as store
from server.memory.store import shared as shared_repo
from server.memory.store.decision_purge import EXTRACTOR, SHARED, Held, key_of, writer_of
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.rows import IdentityKey
from server.observability import audit, metrics
from server.workers import pass_context

log = logging.getLogger(__name__)

# not a setting: the derived purge groups a cascade pass runs, each at most `GROUP_KEYS` keys
# of one writer, so at most this many times `GROUP_KEYS` rows; the rows past it keep their
# decisions for the next pass
DERIVED_GROUPS_PER_PASS: Final = 50
# The audit reason of R4w's retire: another hand deleted a row resting on a rolling copy,
# and its edges are kept for the copy's window.
WINDOW_DELETE: Final = "deleted_in_window"
# The fields of an audit subject that name the decision's document: left out of a subject
# about a decision whose label the batch did not read (`Batch.labelled`).
DOCUMENT_FIELDS: Final = frozenset({"address_sha256", "doc_namespace"})


@dataclass(slots=True)
class Batch:
    """One batch of one namespace's keys as the cascade read it. `edges`: each key's
    edges that are not deleted, in address order; `live`: whether each cited document is
    live where its last write is; `causes`: (cause, record time) of each gone edge;
    `purge_waits`: the keys whose version purge `act_versions` left for the mutation
    tables or for the purge under the key's other name, which leaves rows there
    (`_take_beside`); `leased`: the keys whose review lease the cascade holds through their act
    (`decision_cascade._act_privately`); `gone_whole`: the re-derivation plan of each key
    `act_versions` judged deleted whole, noted once the delete took it out of every read
    (`note_gone_whole`); `beside`: the served row under a key's other name while its head
    is under the namespace's name (a supersede that failed), or the cascade's tombstone
    there under a privacy cause, whose purge is owed, and `beside_authors` the author of
    each served one's content (`decision_cascade._where_stored`); `unjudged_there`: the
    row under a key's other name that is neither the head nor beside it (a move back's
    tombstone, another hand's, a row in a status the cascade does not judge), which no
    verdict judges; `taken`: the keys whose row beside `act_versions` tombstoned
    (`_take_beside`); `acted_there`: the keys an act wrote something of under their other
    name (a row there tombstoned or retired, a version there redacted, the purge there run
    while a row stands there, or a delete that purges both names), whose audit subjects
    carry the label of the row there (`labelled`)."""

    org: str
    namespace: str
    pass_id: str
    heads: Mapping[str, MemoryRow]
    edges: Mapping[str, list[LineageEdge]]
    live: Callable[[DocRef], bool]
    causes: Mapping[tuple[str, str, str], tuple[str, datetime | None]]
    counts: Counter[str]
    subjects: list[dict[str, Any]] = field(default_factory=list)
    purge_waits: set[str] = field(default_factory=set)
    leased: set[str] = field(default_factory=set)
    gone_whole: dict[str, decision_rederive.Queueing] = field(default_factory=dict)
    beside: Mapping[str, MemoryRow] = field(default_factory=dict)
    beside_authors: Mapping[str, str] = field(default_factory=dict)
    unjudged_there: Mapping[str, MemoryRow] = field(default_factory=dict)
    taken: set[str] = field(default_factory=set)
    acted_there: set[str] = field(default_factory=set)

    def key(self, memory_key: str) -> MemoryKey:
        return (self.namespace, EXTRACTOR_AGENT, "-", "-", memory_key)

    def cause_of(self, memory_key: str, e: LineageEdge) -> str:
        if self.live(e.address):
            return ""
        return self.causes.get((memory_key, *e.address), ("", None))[0]

    def own(self, memory_key: str) -> list[LineageEdge]:
        head = self.heads.get(memory_key)
        return own_edges(head.memory_id if head is not None else None, self.edges[memory_key])

    def earlier(self, memory_key: str) -> list[LineageEdge]:
        head = self.heads.get(memory_key)
        return earlier_edges(head.memory_id if head is not None else None, self.edges[memory_key])

    def audit(
        self,
        memory_key: str,
        action: str,
        reason: str,
        cause: str,
        ref: DocRef,
        *,
        row: MemoryRow | None = None,
        **counts: int,
    ) -> None:
        """An audit subject about the decision `memory_key`: its head's, or `row`'s for an
        act on another of its rows (`labelled`)."""
        head = row or self.heads.get(memory_key)
        edges = self.edges[memory_key]
        subject = {
            "memory_id": head.memory_id if head is not None else edges[0].memory_id,
            "action": action,
            "reason": reason,
            "cause": cause,
            "address_sha256": address_sha256(ref[1]),
            "doc_namespace": ref[0],
            "pass_id": self.pass_id,
            **counts,
        }
        self.subjects.append(self.labelled(memory_key, subject))
        metrics.record_decision_cascade(action, 1)

    def labelled(self, memory_key: str, subject: dict[str, Any]) -> dict[str, Any]:
        """`subject`, an audit subject about the decision `memory_key` and one of its
        documents, carrying the label of the decision's head as the batch read it, and for a
        key an act wrote something of under its other name (`acted_there`) that of the row
        beside the head (`beside`) or the row there no verdict judges (`unjudged_there`), if
        any (`audit_label.with_labels`), whether or not the act wrote a row a note reaches:
        a decision carries the removal entries of the documents it is mined from, so only a
        reader of the decision, who reads or reached the document, is served the row. An act
        on the head alone takes no label of a row there, so whether its subject is served
        does not turn on a row its reader may not read. For a key whose head the batch did
        not read (a purge that took the head and confirmed on a later pass), whose label is
        not known, the subject leaves the document out (`DOCUMENT_FIELDS`), which is what
        the label guards, and is stored as the request's notes leave it: the record of the
        purge stays listed and tells no reader the document."""
        head = self.heads.get(memory_key)
        if head is None:
            return {k: v for k, v in subject.items() if k not in DOCUMENT_FIELDS}
        there = None
        if memory_key in self.acted_there:
            there = self.beside.get(memory_key) or self.unjudged_there.get(memory_key)
        rows = [head, *([there] if there is not None else [])]
        labels = [audit_label.label_of(r) for r in rows]
        return audit_label.with_labels(self.org, self.namespace, subject, labels)

    def first_gone(self, memory_key: str) -> DocRef:
        """The first gone own document, else the first document: what an audit row
        names."""
        own = self.own(memory_key) or self.edges[memory_key]
        return next((e.address for e in own if not self.live(e.address)), own[0].address)

    def document(self, memory_key: str) -> dict[str, str]:
        """The fields of an audit subject that name the document it is about
        (`first_gone`)."""
        ref = self.first_gone(memory_key)
        return {"address_sha256": address_sha256(ref[1]), "doc_namespace": ref[0]}


@dataclass(slots=True)
class _Unaddressed(Batch):
    """A batch of keys whose edges all read `deleted` (`settle_in_shadow`): no edge
    stands, no document is read, and an audit subject names none, since a `deleted` edge
    keeps no address."""

    def document(self, memory_key: str) -> dict[str, str]:
        return {}


def verdict_of(
    batch: Batch, memory_key: str, authors: Mapping[str, str], others: set[str], now: datetime
) -> tuple[Verdict | None, str]:
    """The key's verdict, and why a person or a process stands behind its served head
    (`frozen_by` over the row, its own edge kept for a restore (`restore_edge`) and the
    author of its content; '' for none). A reason on the row beside keeps that row against
    a delete `decide` gives for the head, unless a provider's terms took a source
    (`_keeps_beside`): the head keeps its own verdict. The verdict is None for a served
    head or row beside it whose author was not read: the frozen rule is never guessed. A
    key the orphaned purge marked reads no author: no one can read it, so nobody stands
    behind it, and `decide` deletes it whole."""
    head = batch.heads.get(memory_key)
    edges = batch.edges[memory_key]
    views = [
        EdgeView(
            state=e.state,
            cause=e.cause,
            kept_by=e.kept_by,
            changed_at=as_aware_utc(e.changed_at),
            judged_version=e.judged_version,
            doc_live=batch.live(e.address),
            doc_cause=batch.cause_of(memory_key, e),
            memory_id=e.memory_id,
        )
        for e in edges
    ]
    view = None
    frozen = ""
    if head is not None:
        view = HeadView(
            served=decision_lineage.served(head),
            tombstoned=head.tombstoned_at is not None,
            rejected=head.tombstoned_at is None and head.status == "rejected",
            trace=head.source_trace or "",
            version=int(head.version),
            memory_id=str(head.memory_id),
            other_writer=memory_key in others,
            windowed=windowed(head.tags or ()),
        )
        if view.served and not orphan_marked(edges):
            author = authors.get(memory_key)
            if author is None:
                return None, ""
            kept = restore_edge(batch.own(memory_key))
            frozen = decision_lineage.frozen_by(head, kept, content_author=author)
    if _beside_reason(batch, memory_key) is None:
        return None, ""
    return decide(head=view, frozen=frozen, edges=views, now=now), frozen


def _beside_reason(batch: Batch, memory_key: str) -> str | None:
    """Why a person or a process stands behind the served row beside the key's head
    (`Batch.beside`), read as `verdict_of` reads the head's: '' for none, for no served
    row there and for a key the orphaned purge marked; None when its author was not
    read."""
    beside = batch.beside.get(memory_key)
    edges = batch.edges[memory_key]
    if beside is None or not decision_lineage.served(beside) or orphan_marked(edges):
        return ""
    author = batch.beside_authors.get(memory_key)
    if author is None:
        return None
    return decision_lineage.frozen_by(
        beside, _beside_kept(batch, memory_key), content_author=author
    )


def _beside_kept(batch: Batch, memory_key: str) -> LineageEdge | None:
    """The edge kept for a person's restore of the row beside the key's head
    (`Batch.beside`, `restore_edge`), None for none."""
    beside = batch.beside.get(memory_key)
    if beside is None:
        return None
    own = own_edges(beside.memory_id, batch.edges[memory_key])
    return restore_edge(own)


def _kept_beside_by(batch: Batch, memory_key: str, cause: str) -> str:
    """Why a removal under `cause` leaves the row beside the key's head (`Batch.beside`)
    as it is: the reason a person or a process stands behind it (`_beside_reason`), '' for
    none and under a provider's terms. A delete then tombstones the head alone
    (`retire_for_privacy`) and purges the namespace's name alone (`act_deletes`, which
    writes why to the key's `deleted` edges, a restore the row's `kept` edge records
    first, `_restored_beside`), as the expiry does (`decision_rederive._expire_key`), once the
    row's history there lost the delete's texts (`_redact_kept_whole`), and a version plan
    leaves the row, whose history loses the plan's (`_take_beside`)."""
    return "" if cause in TERMS_CAUSES else _beside_reason(batch, memory_key) or ""


def _restored_beside(batch: Batch, memory_key: str, kept: str) -> bool:
    """Whether the row a delete leaves beside the key's head for the reason `kept`
    (`_kept_beside_by`; '' for none) has a person's restore on its own `kept` edge
    (`decision_lineage.restore_recorded`), whatever reason comes first: the purge writes
    it, the one reason the row cannot show (`decision_purge.purge_decisions`)."""
    beside = batch.beside.get(memory_key)
    if not kept or beside is None:
        return False
    return decision_lineage.restore_recorded(beside, _beside_kept(batch, memory_key))


def _keeps_beside(batch: Batch, memory_key: str, cause: str) -> bool:
    """Whether a removal under `cause` leaves the row beside the key's head as it is
    (`_kept_beside_by`)."""
    return bool(_kept_beside_by(batch, memory_key, cause))


async def act(batch: Batch, memory_key: str, verdict: Verdict) -> bool:
    """Run a verdict other than `delete`; False leaves the key for the next pass (a write
    contended or failed, or an edge rewritten since the read)."""
    try:
        return await _ACTS[verdict.action](batch, memory_key, verdict)
    except AdmissionContendedError:
        return False  # judged again next pass
    except Exception as e:  # noqa: BLE001 — one key's failure must not stop the batch
        log.warning("decision_cascade: %s of %s failed: %s", verdict.action, memory_key, e)
        pass_context.note_failure(e, verdict.action)
        return False


async def _tombstone(head: MemoryRow, trace: str, *, keep_runs: bool = False) -> int:
    """The cascade's tombstone of `head`: no content refusal, exact over the head read,
    then what was derived from it (with `keep_runs`, all but the key's procedure runs,
    which the caller's purge takes), then the event. Answers its version."""
    from server.memory.app import handlers

    version = version_over(head)
    await handlers._write_tombstone_row(
        head, version=version, trace=trace, refuse_value=False, exact=True
    )
    try:
        # A head that holds a procedure loses its run ledger with it, unless `keep_runs`.
        with governance_journal.not_journalled("decision.cascade"):
            await handlers._retire_derived(
                head, version=version, op="decision.cascade", keep_runs=keep_runs
            )
    finally:
        await webhooks.announce([("memory.tombstoned", memory_change(head, version))])
    return version


async def _retire(batch: Batch, memory_key: str, verdict: Verdict) -> bool:
    """R5, R10: the row's own edges written `retired`, after its tombstone unless that is
    in already. R4w: another hand's tombstone is in, and the edges wait for the rolling
    leg's stamp, whether or not a source of the row is gone, so its audit names the delete
    (`WINDOW_DELETE`), not a source removal."""
    head = batch.heads[memory_key]
    own = batch.own(memory_key)
    if verdict.memory_write:
        judged = await _tombstone(head, cascade_trace(verdict.cause))
    else:
        judged = int(head.version)  # R5, R4w: the tombstone is in; only the edges are left
    written = await store.set_edge_state(
        own, state="retired", cause=verdict.cause, pass_id=batch.pass_id, judged_version=judged
    )
    if written < len(own):
        return False
    batch.counts["retired"] += 1
    r4w = not verdict.memory_write and not is_cascade(head.source_trace)
    batch.audit(
        memory_key,
        "retired",
        WINDOW_DELETE if r4w else f"source_removed:{verdict.cause}",
        verdict.cause,
        batch.first_gone(memory_key),
    )
    return True


def _marking(batch: Batch, memory_key: str, e: LineageEdge) -> str:
    """The privacy cause an earlier edge carries or its document's removal gives; ''."""
    if e.cause in PRIVACY_CAUSES:
        return e.cause
    cause = batch.cause_of(memory_key, e)
    return cause if cause in PRIVACY_CAUSES else ""


async def _keep(batch: Batch, memory_key: str, verdict: Verdict) -> bool:
    """R8: the row stays. An own edge whose document is gone, or that carries its
    own privacy mark, is written `kept` with the verdict's reason and cause, and each
    earlier edge the mark names with its own cause; under a privacy cause their quotes
    and check flags are emptied. An own edge whose document is live follows it: `kept`
    or `retired` goes `live` (R11), any other stays. So a mark that reaches the row only
    through an earlier edge writes no own edge at a live document, and the key settles;
    an own edge at a gone document takes the mark's privacy cause and loses its quotes.
    For a row stored apart under a privacy cause, the steps of a version plan that leave
    the row run first (`_settle_apart`), and the edges are written once they are done:
    while they wait, or when they fail, the edges to keep stay in their state, emptied of
    their words (`_empty_in_place`), so the key is selected again, which a `kept` edge under
    a privacy cause of a served decision is not."""
    version = int(batch.heads[memory_key].version)
    kept: dict[str, list[LineageEdge]] = defaultdict(list)
    back: list[LineageEdge] = []
    for e in batch.own(memory_key):
        if batch.live(e.address) and not privacy_marked(e):
            if e.state in ("kept", "retired"):
                back.append(e)
        elif _unlike(e, verdict.kept_by, verdict.cause, version):
            kept[verdict.cause].append(e)
    for e in batch.earlier(memory_key):
        cause = _marking(batch, memory_key, e)
        if cause and _unlike(e, verdict.kept_by, cause, version):
            kept[cause].append(e)
    if verdict.cause in PRIVACY_CAUSES and _apart_by_version(batch, memory_key):
        settled = False
        try:
            settled = await _settle_apart(batch, memory_key, verdict)
        finally:
            if not settled:  # the settle waits, or raised
                await _empty_in_place(batch, [e for es in kept.values() for e in es])
        if not settled:
            return False
    for cause, edges in sorted(kept.items()):
        written = await store.set_edge_state(
            edges,
            state="kept",
            cause=cause,
            kept_by=verdict.kept_by,
            pass_id=batch.pass_id,
            judged_version=version,
            scrub_text=cause in PRIVACY_CAUSES,
        )
        if written < len(edges):
            return False
    if not await _turn_live_leased(batch, memory_key, back, version):
        return False
    turned = [
        e for es in kept.values() for e in es if (e.state, e.kept_by) != ("kept", verdict.kept_by)
    ]
    if turned:
        batch.counts["kept"] += 1
        batch.audit(
            memory_key,
            "restored" if verdict.kept_by == RESTORED else "kept",
            f"source_removed:{verdict.cause}",
            verdict.cause,
            next(
                (e.address for e in turned if not batch.live(e.address)),
                batch.first_gone(memory_key),
            ),
        )
    return True


async def _empty_in_place(batch: Batch, edges: Sequence[LineageEdge]) -> None:
    """`edges` that carry words (quotes, check flags, a speaker) written in their state,
    cause and reason with none, while their keep waits for the settle of a decision stored
    apart (`_keep`): the decision stays served, so none of them may serve a removed
    document's words. One rewritten since the read is left to the next pass."""
    groups: dict[tuple[str, str, str], list[LineageEdge]] = defaultdict(list)
    for e in edges:
        if e.quotes or e.check_flags or e.speaker or e.speaker_keys:
            groups[(e.state, e.cause, e.kept_by)].append(e)
    for (state, cause, kept_by), group in sorted(groups.items()):
        await store.set_edge_state(
            group, state=state, cause=cause, kept_by=kept_by, pass_id=batch.pass_id, scrub_text=True
        )


async def _settle_apart(batch: Batch, memory_key: str, verdict: Verdict) -> bool:
    """The steps of a version plan that leave the row as it is, for a decision kept by its
    row stored apart (`judged_whole`) under a privacy cause, once every live server keeps
    one record per mined decision. Its records and its memory versions from before the move
    stay under the namespace's name, where `memory.history` serves them: its rows
    (`past_time`), its `decision_versions` (`decision_history.versions`, over
    `decision_versions_read.versions`), and `memory.chain`'s version ends
    (`decision_history._served_in`). The plan keeps the active version by the row's reason
    (`verdict.kept_by`), so it moves no row (`move_row` False), and it strips no version for
    its remaining sources to state again, since that would write the row, which takes no new
    version there: such a version is purged. Under the decision's review lease, never waited
    for, unless the cascade holds it (`batch.leased`), the kept versions are restamped
    without the people fields the removed author's source gave them and the rest settled
    (`decision_purge.settle_versions`), then, unless the mutation tables are behind, the
    row's own history under the other name loses the texts of the versions a removed source
    supported, its own text kept (`_redact_kept_there`), and once nothing of them is left
    there, those versions are purged (`decision_purge.purge_versions`). No protection rule
    judges these writes, as none judges a plan's. False leaves the key for the next pass,
    which selects it again (a busy lease, a purge or redaction waiting, which names the key
    in `batch.purge_waits`, a record moved since its read)."""
    if not await decision_gates.versions_ready():
        return True
    try:
        with protection.exempt("source_purge"):
            if memory_key in batch.leased:
                return await _settle_apart_leased(batch, memory_key, verdict)
            memory_id = str(batch.heads[memory_key].memory_id)
            async with review_lease(batch.org, memory_id, wait_s=0):
                return await _settle_apart_leased(batch, memory_key, verdict)
    except (OverloadedError, PreconditionFailedError):
        return False  # judged again next pass


async def _settle_apart_leased(batch: Batch, memory_key: str, verdict: Verdict) -> bool:
    """`_settle_apart` under the decision's review lease."""
    head = batch.heads[memory_key]
    planned = await _plan(batch, memory_key, head, verdict.kept_by, apart=True)
    if planned is None or planned.plan.current is None:
        return True  # no version to settle: the row alone is kept
    plan, key = planned.plan, batch.key(memory_key)
    if not (plan.purged or plan.retired or plan.restamped or plan.scrub or plan.proposals):
        return True
    await decision_purge.settle_versions(batch.org, key, plan, row=head)
    if plan.purged or plan.scrub or plan.proposals:
        if await decision_purge.mutations_behind():
            batch.counts["purge_deferred"] += 1
            batch.purge_waits.add(memory_key)
            return False
        if await _redact_kept_there(batch, memory_key, head, planned.versions, plan, behind=False):
            batch.purge_waits.add(memory_key)
            return False  # the row's history waits, and the plan's purge with it
        await decision_purge.purge_versions(batch.org, key, plan)
    batch.counts["versions_purged"] += len(plan.purged)
    batch.counts["versions_retired"] += len(plan.retired)
    batch.audit(
        memory_key,
        "versions",
        f"source_removed:{plan.cause}",
        plan.cause,
        next(at for at, c in _removals(batch, memory_key).items() if c == plan.cause),
        versions_purged=len(plan.purged),
        versions_retired=len(plan.retired),
        versions_rederiving=0,
    )
    return True


def _unlike(e: LineageEdge, kept_by: str, cause: str, version: int) -> bool:
    """The edge is not yet `kept` for this reason and cause, judged at this version."""
    return (e.state, e.kept_by, e.cause, e.judged_version) != ("kept", kept_by, cause, version)


async def _judge(batch: Batch, memory_key: str, verdict: Verdict) -> bool:
    """R0, R6: record the head version judged on own live, kept and retired edges, so no
    arm selects the key until the row moves."""
    version = int(batch.heads[memory_key].version)
    groups: dict[tuple[str, str, str], list[LineageEdge]] = defaultdict(list)
    for e in batch.own(memory_key):
        if e.state in ("live", "kept", "retired") and e.judged_version != version:
            groups[(e.state, e.cause, e.kept_by)].append(e)
    for (state, cause, kept_by), edges in sorted(groups.items()):
        written = await store.set_edge_state(
            edges,
            state=state,
            cause=cause,
            kept_by=kept_by,
            pass_id=batch.pass_id,
            judged_version=version,
        )
        if written < len(edges):
            return False
    batch.counts["judged"] += 1
    return True


async def _revive(batch: Batch, memory_key: str, verdict: Verdict) -> bool:
    """R3: the documents are back within the window, so the row is restored. A row whose
    text was refused or redacted since, or past the window, stays tombstoned with its
    edges `retired`, as for another writer's record (R3r). Under the decision's review
    lease, never waited for, taken before the row is restored (`_leased`): the own
    `retired` edges are stamped a document's restore first
    (`decision_lineage.stamp_restore`), so a revive cut short between the row and the
    edges leaves a row that answers to its documents (`lineage.restore_marked`), and a
    restore that did not bring the row back clears the stamp again: strictly on a row found
    served, which a person's restore between the batch's read and the stamp brought back
    (`decision_lineage.clear_served_stamps`). A row found served whose own edge the batch
    read stamped was brought back by that document's restore, whose live write misses the
    version this stamp moved: the revive finishes it, as `decision_lineage._restore_one`
    does."""
    retired = [e for e in batch.own(memory_key) if e.state == "retired"]
    try:
        async with _leased(batch, memory_key):
            stamped = await decision_lineage.stamp_restore(retired)
            if stamped is None:
                return False  # an edge moved since the read: judged again next pass
            try:
                out = await decision_lineage.restore_row(batch.org, batch.namespace, memory_key)
            except Exception:
                await _clear_stamps(batch, memory_key, stamped)
                raise
            if out is None or out.expired or out.redacted:
                await decision_lineage.clear_restore_stamps(stamped)  # this revive wrote no row
                return True
            if not out.restored and not _documents_row(batch, memory_key, retired, out):
                await decision_lineage.clear_served_stamps(stamped)
                return False
            turned = await _turn_live(batch, memory_key, stamped, int(out.version or 0))
    except OverloadedError:
        return False  # judged again next pass
    batch.counts["restored"] += 1
    batch.audit(
        memory_key, "restored", "source_restored", verdict.cause, batch.own(memory_key)[0].address
    )
    return turned


def _documents_row(
    batch: Batch, memory_key: str, retired: Sequence[LineageEdge], out: MemoryRestoreOutput
) -> bool:
    """Whether the row the revive's restore found live is the head it read, with an own
    edge read carrying a document restore's stamp: that restore's row."""
    return out.memory_id == str(batch.heads[memory_key].memory_id) and any(
        e.kept_by == DOCUMENT_RESTORE for e in retired
    )


@contextlib.asynccontextmanager
async def _leased(batch: Batch, memory_key: str) -> AsyncIterator[None]:
    """The decision's review lease for the block, never waited for (a busy one raises
    OverloadedError), unless the cascade holds it through the act (`batch.leased`)."""
    if memory_key in batch.leased:
        yield
        return
    async with review_lease(batch.org, str(batch.heads[memory_key].memory_id), wait_s=0):
        yield


async def _clear_stamps(batch: Batch, memory_key: str, stamped: Sequence[LineageEdge]) -> bool:
    """Clear a document restore's stamp on the head's own `stamped` edges while the head,
    read again under the lease the caller holds, is still the tombstoned row the batch
    read: a restore that raised may have brought the row back first, and its stamp then
    keeps the row answering to its documents. Whether nothing is left to clear; best
    effort (`decision_lineage.clear_restore_stamps`)."""
    try:
        head = await _head_now(batch, memory_key)
    except Exception as e:  # noqa: BLE001 — best effort: the next pass clears a stamp it finds
        log.warning("decision_cascade: reading %s to clear its stamp failed: %s", memory_key, e)
        return False
    if (
        head is None
        or head.tombstoned_at is None
        or str(head.memory_id) != str(batch.heads[memory_key].memory_id)
    ):
        return True
    return await decision_lineage.clear_restore_stamps(stamped)


async def _release(batch: Batch, memory_key: str, verdict: Verdict) -> bool:
    """R6, R11: the documents are live again, so kept and retired own edges are live."""
    edges = [e for e in batch.own(memory_key) if e.state in ("kept", "retired")]
    return await _turn_live_leased(batch, memory_key, edges, int(batch.heads[memory_key].version))


async def _turn_live_leased(
    batch: Batch, memory_key: str, edges: list[LineageEdge], version: int
) -> bool:
    """`_turn_live` under the decision's review lease, never waited for, unless the
    cascade holds it through the act (`batch.leased`): the unmark restamps the decision's
    records, which every other writer of them does under that lease. False on a busy
    lease, which leaves the key for the next pass."""
    if not edges:
        return True
    try:
        async with _leased(batch, memory_key):
            return await _turn_live(batch, memory_key, edges, version)
    except OverloadedError:
        return False


async def _turn_live(batch: Batch, memory_key: str, edges: list[LineageEdge], version: int) -> bool:
    """Write the edges `live`, with no reason or cause, judged at `version`, once the
    versions they support no longer read `source_gone`; False when a record or an edge
    was rewritten since the read. The caller holds the decision's review lease."""
    if not edges:
        return True
    if not await decision_current.unmark_source_gone(batch.org, batch.namespace, memory_key, edges):
        return False
    written = await store.set_edge_state(
        edges, state="live", pass_id=batch.pass_id, judged_version=version
    )
    return written == len(edges)


async def _drop(batch: Batch, memory_key: str, verdict: Verdict) -> bool:
    """R2, R4: the row is gone or another hand deleted it; its own live edges go, each
    only up to the version read. Under R4 a PR's edge stays while its address reads live:
    it is how read-back tells a person's delete of a decision the PR states
    (`lineage.deleted_by_principal`), and no arm selects a tombstoned row by it. A served
    row stored apart that `judged_whole` drops keeps its edges at live documents, and
    stays."""
    own = batch.own(memory_key)
    if memory_key in batch.heads:
        own = [e for e in own if not (is_pr_address(e.source_uri) and batch.live(e.address))]
    if _served_apart(batch, memory_key):
        own = [e for e in own if not batch.live(e.address)]
    await store.drop_edges(batch.org, own)
    return True


async def _nothing(batch: Batch, memory_key: str, verdict: Verdict) -> bool:
    """R12, R13 and every other key the verdict leaves. A document restore's stamp on a
    tombstoned head's own `retired` edges, left by a restore stopped between the stamp and
    the row, is cleared under the decision's review lease, never waited for, so a person's
    later `memory.restore` of the row reads as one (`lineage.restore_marked`)."""
    head = batch.heads.get(memory_key)
    if head is None or head.tombstoned_at is None:
        return True
    stamped = [
        e for e in batch.own(memory_key) if (e.state, e.kept_by) == ("retired", DOCUMENT_RESTORE)
    ]
    if not stamped:
        return True
    try:
        async with _leased(batch, memory_key):
            return await _clear_stamps(batch, memory_key, stamped)
    except OverloadedError:
        return False  # judged again next pass


_ACTS: Mapping[str, Callable[[Batch, str, Verdict], Awaitable[bool]]] = {
    "retire": _retire,
    "keep": _keep,
    "judge": _judge,
    "revive": _revive,
    "release": _release,
    "drop": _drop,
    "none": _nothing,
}


def _removals(batch: Batch, memory_key: str) -> dict[DocRef, str]:
    """Each own edge's document a removal took, with its cause, in address order: the
    edge's own privacy mark, else the cause of its gone document."""
    return {
        e.address: e.cause if privacy_marked(e) else batch.cause_of(memory_key, e)
        for e in batch.own(memory_key)
        if privacy_marked(e) or not batch.live(e.address)
    }


def by_version(batch: Batch, memory_key: str) -> bool:
    """Whether the key is judged version by version (`act_versions`): a served decision
    one of whose own documents a privacy removal took, or one gone while another is left.
    A decision with an own `refused` edge, or an earlier edge a privacy removal marks, is
    judged whole, as is one whose every document went without a privacy cause, and one
    stored apart (`judged_whole`)."""
    head = batch.heads.get(memory_key)
    if head is None or not decision_lineage.served(head) or _served_apart(batch, memory_key):
        return False
    own = batch.own(memory_key)
    if any(e.state == "refused" for e in own) or any(
        _marking(batch, memory_key, e) for e in batch.earlier(memory_key)
    ):
        return False
    out = _removals(batch, memory_key)
    return any(c in PRIVACY_CAUSES for c in out.values()) or 0 < len(out) < len(own)


def _served_apart(batch: Batch, memory_key: str) -> bool:
    """Whether the key's head as the batch read it is served and stored under the key's
    other name, where a move stored the decision (`decision_cascade._where_stored`)."""
    head = batch.heads.get(memory_key)
    return head is not None and head.namespace != batch.namespace and decision_lineage.served(head)


def _apart_by_version(batch: Batch, memory_key: str) -> bool:
    """Whether the key's served head is stored apart (`_served_apart`) in the state
    `by_version` judges version by version under the namespace's name: a removal reached
    an own edge or document (`_removals`), no own edge is refused and no earlier edge
    marked."""
    return (
        _served_apart(batch, memory_key)
        and not any(e.state == "refused" for e in batch.own(memory_key))
        and not any(_marking(batch, memory_key, e) for e in batch.earlier(memory_key))
        and bool(_removals(batch, memory_key))
    )


def judged_whole(batch: Batch, memory_key: str, verdict: Verdict, frozen: str) -> Verdict:
    """The verdict of a key whose served head is stored apart, judged whole, never version
    by version (`by_version`): a decision's row there takes no new version
    (`labels.refuse_kind_row_in_shadow`), so no plan moves the row off what a removal
    took. Once a removal reached an own edge or document, and no own edge is refused and
    no earlier edge marked (`_apart_by_version`), the row stays while a person or a
    process stands behind it (`_active_frozen`), its own edges at removed documents kept
    (R8, with their quotes emptied under a privacy cause, and the plan's steps that leave
    the row run over its versions, `_settle_apart`), unless a provider's terms took a
    source. Otherwise, under a privacy cause (a provider's terms first), it goes whole,
    as when a plan keeps no version (`_whole`); with none, its own edges at gone documents
    are dropped and the row stays served with the rest, so a document that left takes
    none of it, as the tombstone under the namespace's name was judged (R4). Any other
    key, and a delete `decide` gave, keep `verdict`."""
    if verdict.action == "delete" or not _apart_by_version(batch, memory_key):
        return verdict
    removals = _removals(batch, memory_key)
    private = [c for c in removals.values() if c in PRIVACY_CAUSES]
    cause = next((c for c in private if c in TERMS_CAUSES), (private or [*removals.values()])[0])
    kept_by = _active_frozen(batch, memory_key, frozen)
    if kept_by and cause not in TERMS_CAUSES:
        return Verdict("keep", cause, kept_by)
    return Verdict("delete" if private else "drop", cause)


async def act_versions(
    batch: Batch,
    memory_key: str,
    verdict: Verdict,
    frozen: str,
    now: datetime,
    *,
    behind: bool = False,
    removed: Collection[str] | None = None,
) -> Verdict | None:
    """Judge each version of a decision `by_version` selects, under its review lease,
    never waited for: once its head and own edges read again stand as the batch read them,
    the plan over its versions (`decision_removal.decide_versions`) is applied (`_apply`),
    then its lineage link set sent as the plan left it. `removed`: the item addresses of
    the sources a privacy removal reached (None when none reached the key), whose links
    the set erases before the plan's first write, so the key settles only once no link
    row names a removed item. Before the plan's settle, what a privacy plan takes is
    purged under the key's other name too, the row beside the head there that states it
    first, unless a person or a process stands behind that row (`_take_beside`). `frozen` is why
    a person or a process stands behind the head (`verdict_of`). `behind`: the mutation
    tables are behind (`decision_purge.mutations_behind`), so the purge of a plan that
    purges a version waits for a later pass, and only the steps before it run. Answers
    the verdict left to run: `verdict` when no version is read, a delete (a retire with
    no privacy cause) when no version stays or the row cannot state the one left
    (`_after_refusal`), the versions its remaining sources could have stated again kept
    for the delete to note (`_gone_whole`), `none` once applied or while a lock holds the
    row against a removal with no privacy cause (the row's live edge at the gone document
    brings the key back at the namespace's next sweep); None leaves the key for the next
    pass (a busy lease, a head or edge moved since the read, an own edge that names no
    version pinned before a settle that makes another version active (`_pinned`), an
    erase not sent, a purge left for a later pass, which `batch.purge_waits` names, a
    write contended or failed)."""
    head = batch.heads[memory_key]
    try:
        async with decision_lineage_links.holding(
            batch.org, batch.namespace, memory_key, str(head.memory_id), wait_s=0
        ) as held:
            stored = await _unmoved(batch, memory_key)
            if stored is None:
                return None
            planned = await _plan(
                batch, memory_key, stored, _active_frozen(batch, memory_key, frozen)
            )
            if planned is None:
                return verdict
            plan, queueing = planned.plan, planned.q
            if plan.current is None:
                return _gone_whole(batch, memory_key, plan, queueing)
            if plan.moves and lock.refuses(stored, "value"):
                # Read before any write, so a lock leaves the records as they are.
                if plan.cause in PRIVACY_CAUSES:
                    return _gone_whole(batch, memory_key, plan, queueing)
                return Verdict("none")
            if plan.idle and not _to_keep(plan, int(head.version)):
                return Verdict("none")
            if plan.current != plan.active and await _pinned(batch, memory_key, plan.active):
                return None  # planned again next pass, over edges that name their version
            # Before the gates open no link row is written.
            links = held if await decision_lineage_links.ready() else None
            if links is not None and removed is not None:
                with pipeline_actor(CASCADE_ACTOR):
                    await links.send(without=removed, erase=True)
            waits = await _take_beside(
                batch, memory_key, plan, planned.versions, now, behind=behind
            )
            try:
                applied = await _apply(
                    batch, memory_key, plan, now, behind=behind, q=queueing, hold=waits
                )
            except HTTPException as e:
                if (left := _after_refusal(e, plan)).action == "none":
                    return left
                return _gone_whole(batch, memory_key, plan, queueing)
            if not applied:
                return None
            if links is not None:
                await _send_left(links)
    except (OverloadedError, AdmissionContendedError, PreconditionFailedError):
        return None  # judged again next pass
    except Exception as e:  # noqa: BLE001 — one key's failure must not stop the batch
        log.warning("decision_cascade: versions of %s failed: %s", memory_key, e)
        pass_context.note_failure(e, "versions")
        return None
    return Verdict("none")


async def _send_left(links: decision_lineage_links.Held) -> None:
    """The decision's lineage link set as the plan left it, as the cascade's; a set not
    sent waits for the key's next lineage event."""
    try:
        with pipeline_actor(CASCADE_ACTOR):
            await links.send()
    except Exception as e:  # noqa: BLE001 — the plan landed; its links wait for the next event
        log.warning("decision_cascade: lineage links of %s not sent: %s", links.memory_key, e)


async def _take_beside(
    batch: Batch,
    memory_key: str,
    plan: VersionPlan,
    versions: Sequence[VersionRead],
    now: datetime,
    *,
    behind: bool,
) -> bool:
    """What `plan` takes under the key's other name. Where a person or a process stands
    behind the served row beside the key's head there and no provider's terms took a source
    (`_keeps_beside`), the row stays served, and its history loses only the texts the plan
    takes, its own text kept (`_redact_kept_there`). A privacy plan that purges, strips or
    scrubs takes there the texts of the versions it purges or strips, each in both its stage
    forms (`VersionRead.statement_hashes`), and those of the memory versions it scrubs under
    the namespace's name (`VersionPlan.scrub`, which outlives a strip that emptied a
    version's statement), and none of the versions that stay: the set the redaction there
    matches, read once (`decision_purge.stating_under_other_name`) where that name holds a
    row, and each take of a row is judged against it. A served row beside that states one of
    those texts is tombstoned with the cascade's privacy trace for the plan's cause
    (`cascade_privacy_trace`), so it leaves every read with the head's settle. Such a plan,
    or a cascade tombstone under a privacy cause there (an earlier pass's), whatever the
    plan, then purges the key under the other name alone on every pass until nothing of it
    is left there, whether or not a row there was read: a purge deletes the row at once and
    may leave the delete of its history for a later call, and a name with nothing left reads
    clean at once (`decision_purge.purge_other_name`). Where that name holds a served row
    that states another text, or a row no verdict judges (`Batch.unjudged_there`), only the
    memory versions there that state a text the plan takes are redacted
    (`decision_purge.redact_other_name`), and the row and the rest of its history stay. A
    live row no verdict judges, in a status the cascade does not judge, is one no one stands
    behind: when it states a text the plan takes, it is tombstoned first, since a redaction
    refuses a live head's version, with the cascade's retire trace (`cascade_trace`), under
    which it stays a row no verdict judges, counted `retired` with a `retired` audit
    subject. The version of a row there that states such a text, its tombstone's once it is
    retired, joins the redaction on every pass, as read under the key's other name, not from
    ClickHouse's history, which may not hold it yet. Answers whether that purge or redaction
    waits (the mutation tables behind, `behind`, or something left there, a version not yet
    in ClickHouse's history included), for which the plan's purge and edges wait too
    (`_apply`'s `hold`), so the key is selected again until nothing is left there. A
    redaction refused as the row's live head, which only a head written there since the read
    can be, ends the wait, the shadow's version left, counted `other_name_refused`, logged
    and noted a failure of the pass (`_redact_there`)."""
    beside = batch.beside.get(memory_key)
    takes = plan.cause in PRIVACY_CAUSES and bool(plan.purged or plan.rederived or plan.scrub)
    if _keeps_beside(batch, memory_key, plan.cause):
        if not takes or beside is None:
            return False
        return await _redact_kept_there(batch, memory_key, beside, versions, plan, behind=behind)
    served = beside is not None and decision_lineage.served(beside)
    if not takes and (beside is None or served):
        return False
    key = batch.key(memory_key)
    row = beside if served else batch.unjudged_there.get(memory_key)
    if takes and row is not None:
        goes, stays = _texts(plan, versions)
        found = await decision_purge.stating_under_other_name(
            batch.org, key, goes, scrubbed=plan.scrub, keeping=stays
        )
        states = row_content_sha256(row) in (goes | set(found.values()))
        if served and states:
            batch.acted_there.add(memory_key)
            await _tombstone(row, cascade_privacy_trace(plan.cause))
            batch.taken.add(memory_key)
        else:
            if states:
                # Named on every pass: a version ClickHouse's history does not hold yet,
                # which its read misses, counts as left (`redact_other_name`).
                version = int(row.version)
                if row.tombstoned_at is None:
                    version = await _retire_there(batch, memory_key, row, plan)
                found = {**found, version: row_content_sha256(row)}
            return await _redact_there(
                batch, memory_key, plan.scrub, goes, stays, found, behind=behind
            )
    if behind:
        return True
    if beside is not None:
        batch.acted_there.add(memory_key)  # the purge there takes that row
    due = due_by(batch, [memory_key], now)
    done = await decision_purge.purge_other_name(batch.org, [key], vectors="window", due_by=due)
    return not done


def _texts(plan: VersionPlan, versions: Sequence[VersionRead]) -> tuple[set[str], set[str]]:
    """The content hashes of the texts `plan` takes, each form of a version it purges or
    strips (`VersionRead.statement_hashes`) less every form of a version it keeps, and
    those of the versions it keeps."""
    going = {*plan.purged, *(s.record_id for s in plan.rederived)}
    stays = {h for v in versions if v.version_id not in going for h in v.statement_hashes}
    goes = {h for v in versions if v.version_id in going for h in v.statement_hashes} - stays
    return goes, stays


async def _redact_kept_there(
    batch: Batch,
    memory_key: str,
    row: MemoryRow,
    versions: Sequence[VersionRead],
    plan: VersionPlan,
    *,
    behind: bool,
) -> bool:
    """A privacy plan's redaction of the history of a row a person or a process keeps under
    the key's other name (the served row beside the head, or the head stored apart): the
    memory versions there that state a text `plan` takes go, and the row's own text in each
    stage form (`decision_purge.own_forms`) is kept with the texts of the versions that
    stay, so its live version is never among them. Answers whether the redaction waits
    (`_redact_kept`)."""
    goes, stays = _texts(plan, versions)
    keeping = stays | decision_purge.own_forms(row, [v.statement_hashes for v in versions])
    return await _redact_kept(batch, memory_key, goes, keeping, plan.scrub, behind=behind)


async def _redact_kept(
    batch: Batch,
    memory_key: str,
    goes: Collection[str],
    keeping: Collection[str],
    scrubbed: Collection[int],
    *,
    behind: bool,
    written_by: Collection[str] = (),
    every: bool = False,
    keep_requests: bool = False,
) -> bool:
    """The memory versions under the key's other name that state one of the texts `goes`,
    that of one of the memory versions `scrubbed` under the namespace's name, or one that
    one of the actors `written_by` wrote there, or with `every` each of them, and none of
    `keeping`, read (`decision_purge.stating_under_other_name`) and redacted, the key's
    change requests kept with `keep_requests`: `written_by` and `every` serve a caller
    that reads no version, once a purge took the namespace's name (`settle_in_shadow`).
    Answers whether the redaction waits (`_redact_there`)."""
    found = await decision_purge.stating_under_other_name(
        batch.org,
        batch.key(memory_key),
        goes,
        scrubbed=scrubbed,
        keeping=keeping,
        written_by=written_by,
        every=every,
    )
    return await _redact_there(
        batch,
        memory_key,
        scrubbed,
        goes,
        keeping,
        found,
        behind=behind,
        written_by=written_by,
        every=every,
        keep_requests=keep_requests,
    )


async def _redact_here(batch: Batch, memory_key: str, keeping: Collection[str]) -> bool:
    """The memory versions of the key's row under the namespace's name, where a move
    stored it back, that state a text the extractor wrote under either name, and none of
    `keeping`, read and redacted (`decision_purge.redact_own_name`), the key's change
    requests kept: the row stays (`settle_in_shadow`). Answers whether one is left, a
    version refused as the row's live head included: a head written since the read, which
    a later turn judges again."""
    key = batch.key(memory_key)
    found = await decision_purge.stating_under_own_name(
        batch.org, key, keeping=keeping, written_by=EXTRACTOR_ACTORS
    )
    out = await decision_purge.redact_own_name(
        batch.org,
        key,
        found=found,
        keeping=keeping,
        written_by=EXTRACTOR_ACTORS,
        keep_requests=True,
    )
    return out.left or out.refused > 0


async def _redact_there(
    batch: Batch,
    memory_key: str,
    scrubbed: Collection[int],
    goes: Collection[str],
    keeping: Collection[str],
    found: Mapping[int, str],
    *,
    behind: bool,
    written_by: Collection[str] = (),
    every: bool = False,
    keep_requests: bool = False,
) -> bool:
    """The redaction of the memory versions `found` under the key's other name
    (`decision_purge.redact_other_name`, over the texts `goes`, the memory versions
    `scrubbed` and the texts the actors `written_by` wrote there, or with `every` each
    version there, less `keeping`, the key's change requests kept with `keep_requests`),
    unless the mutation tables are behind. Answers whether it waits: behind with a version
    found, or a version left there after it, one whose write had not reached ClickHouse's
    history included. A version refused as the row's live head, which only a head written
    there since the read can be, ends the wait, counted `other_name_refused`, logged and
    noted a failure of the pass."""
    if behind:
        return bool(found)
    if found:
        batch.acted_there.add(memory_key)
    out = await decision_purge.redact_other_name(
        batch.org,
        batch.key(memory_key),
        goes,
        found=found,
        scrubbed=scrubbed,
        keeping=keeping,
        written_by=written_by,
        every=every,
        keep_requests=keep_requests,
    )
    if out.refused:
        batch.counts["other_name_refused"] += out.refused
        log.warning(
            "decision_cascade: %d version(s) of %s in %s/%s refused under the other name",
            out.refused,
            memory_key,
            batch.org,
            batch.namespace,
        )
        pass_context.note_failure(RuntimeError("HEAD_REFUSED"), "redact_other_name")
        return False
    return out.left


async def _retire_there(batch: Batch, memory_key: str, row: MemoryRow, plan: VersionPlan) -> int:
    """The cascade's tombstone of the live row under the key's other name that no verdict
    judges, under the retire trace for the plan's cause, counted and audited as a retire
    of that row. Answers its version, which holds the row's text."""
    batch.acted_there.add(memory_key)
    version = await _tombstone(row, cascade_trace(plan.cause))
    batch.counts["retired"] += 1
    ref = next(at for at, c in _removals(batch, memory_key).items() if c == plan.cause)
    batch.audit(memory_key, "retired", f"source_removed:{plan.cause}", plan.cause, ref, row=row)
    return version


async def _pinned(batch: Batch, memory_key: str, active: str | None) -> bool:
    """Whether an own edge names no version (`tagged`) and was pinned to the `active` one,
    as a placement pins it: such an edge supports whichever version is active, so once a
    settle made another active, a replay of the plan would read it as a source of that
    one."""
    untagged = [e for e in batch.own(memory_key) if not tagged(e)]
    if active is None or not untagged:
        return False
    await store.pin_edges(batch.org, untagged, active)
    return True


def _whole(plan: VersionPlan) -> Verdict:
    """The whole decision's verdict once none of its versions can stay: delete under a
    privacy cause, else retire."""
    return Verdict("delete" if plan.cause in PRIVACY_CAUSES else "retire", plan.cause)


def _gone_whole(
    batch: Batch, memory_key: str, plan: VersionPlan, q: decision_rederive.Queueing | None
) -> Verdict:
    """The whole decision's verdict (`_whole`). Only a privacy removal strips a version,
    and its verdict deletes the decision: the versions its remaining sources could have
    stated again (`q`) are kept for the delete, which notes them purged once it took the
    decision out of every read (`note_gone_whole`), so a stripped version is never served
    as settled before then."""
    verdict = _whole(plan)
    if q is not None and verdict.action == "delete":
        batch.gone_whole[memory_key] = q
    return verdict


def _after_refusal(e: HTTPException, plan: VersionPlan) -> Verdict:
    """The verdict left once the move of the row to the version left was refused
    (`decision_current.ROW_REFUSALS`): the blacklist refuses its text, so the decision
    goes whole as with no version left; a lock set since the plan's read refuses the
    change of value, which leaves a privacy removal to the whole delete (past any lock, as
    an erasure step) and otherwise holds the decision until the lock lapses (`none`, as a
    lock read before any write does). Any other refusal is raised again."""
    code = decision_current.row_refusal(e)
    if code is None:
        raise e
    if code == "LOCKED" and plan.cause not in PRIVACY_CAUSES:
        return Verdict("none")
    return _whole(plan)


def _active_frozen(batch: Batch, memory_key: str, frozen: str) -> str:
    """Why a person or a process stands behind the active version: while an own document
    is gone, a person's restore the own edges mark (`restore_marked`) over the row's reason,
    as R8 keeps it, so a newly kept edge carries the restore the others do and the row
    stays once that reason is undone; else the row's reason, a restore's included only
    while an own document is gone (R8, R11)."""
    own = batch.own(memory_key)
    if all(batch.live(e.address) for e in own):
        return "" if frozen == RESTORED else frozen
    return RESTORED if restore_marked(own) else frozen


async def _head_now(batch: Batch, memory_key: str) -> MemoryRow | None:
    """The key's head as stored now, tombstoned or not."""
    ident = (batch.org, *batch.key(memory_key))
    found = await memory_rows_by_identity_keys([ident], sequential=True, include_tombstoned=True)
    return found.get(ident)


async def _unmoved(batch: Batch, memory_key: str) -> MemoryRow | None:
    """The head read again, while it and the own edges stand as the batch read them;
    None otherwise."""
    read = batch.heads[memory_key]
    head = await _head_now(batch, memory_key)
    if head is None or (str(head.memory_id), int(head.version)) != (
        str(read.memory_id),
        int(read.version),
    ):
        return None
    stored = await decision_current.key_edges(batch.org, batch.key(memory_key), str(head.memory_id))
    unmoved = {(e.address, e.version) for e in stored if e.state != "deleted"} == {
        (e.address, e.version) for e in batch.own(memory_key)
    }
    return head if unmoved else None


class _Planned(NamedTuple):
    plan: VersionPlan
    q: decision_rederive.Queueing | None
    versions: Sequence[VersionRead]  # what the plan was made over


async def _plan(
    batch: Batch, memory_key: str, head: MemoryRow, frozen: str, *, apart: bool = False
) -> _Planned | None:
    """The plan over the decision's versions, its proposals included, as stored now, for
    its `head` as read again: a person or a process stands behind the active version by
    its row's reason (`frozen`), and behind any other version a standing review names
    (`_reviewed`) or whose record holds a recorded outcome. A version a removed author's
    source gave its words while another source supports it is stripped for its remaining
    sources to state again when `decision_rederive.rederivable` queues it, which the plan
    is made again for, kept as it is when they stated it again for this removal already
    (a replay), and purged otherwise; a replay also scrubs the memory versions an earlier
    pass read as holding the removed words before its strip hid them from this read
    (`Queueing.scrub`). `apart`: `head` is stored under the key's other name
    (`_settle_apart`), so no version is queued, and the row's tags, which no write takes
    off there, are not read. None when the decision holds no active record, or more
    review records than one read folds: the caller judges it whole."""
    key = batch.key(memory_key)
    with own_write_reads():
        read = await decision_versions_read.versions(
            batch.org, batch.namespace, [memory_key], with_proposals=True
        )
    versions = read.get(key)
    if not versions:
        return None
    reviewed = await _reviewed(batch, memory_key, versions)
    if reviewed is None:
        return None
    reasons = {v.version_id: "outcome" for v in versions if v.outcome_recorded}
    reasons |= dict.fromkeys(reviewed, "attested")
    active = next((v.version_id for v in versions if v.status == "active"), None)
    if active is not None and frozen:
        reasons[active] = frozen
    own, out = batch.own(memory_key), _removals(batch, memory_key)
    row_tags = () if apart else head.tags or ()
    plan = decide_versions(versions, own, out, frozen=reasons, row_tags=row_tags)
    if apart:
        return _Planned(plan, None, versions)
    removed = {
        at: batch.causes.get((memory_key, *at), ("", None))[1]
        for at, cause in out.items()
        if cause in PRIVACY_CAUSES
    }
    q = await decision_rederive.rederivable(batch.org, key, plan, own, removed)
    if q is not None and (q.sources or q.restated or q.scrub):
        plan = decide_versions(
            versions,
            own,
            out,
            frozen=reasons,
            row_tags=row_tags,
            queued_ids=q.sources,
            restated_ids=q.restated,
            prior_scrub=q.scrub,
        )
    return _Planned(plan, q, versions)


async def _reviewed(
    batch: Batch, memory_key: str, versions: Sequence[VersionRead]
) -> set[str] | None:
    """The versions a standing review names (a person's confirmation or correction, or a
    process's check, not withdrawn or cleared): one of the memory versions that held the
    version's text has the content the review stands at. None when the decision holds
    more review records than one read folds."""
    memory_id = str(batch.heads[memory_key].memory_id)
    with decision_reads():
        read = await decision_reviews.records_of(batch.org, [(batch.namespace, memory_id)])
    if read.unread(memory_id):
        return None
    stands_at = {r.sha256_after for r in live_reviews(read.get(memory_id))}
    if not stands_at:
        return set()
    writer = (*EXTRACTOR_WRITER, memory_key)
    with decision_reads():
        history = await records.writer_versions(batch.org, batch.namespace, [writer])
    held = {v.version for v in history.get(writer, []) if v.content_sha256 in stands_at}
    return {v.version_id for v in versions if held.intersection(v.memory_versions)}


def _to_keep(plan: VersionPlan, version: int) -> list[LineageEdge]:
    """The plan's kept edges not yet `kept` for their reason and cause at `version`."""
    return [k.edge for k in plan.kept if _unlike(k.edge, k.kept_by, k.cause, version)]


async def _apply(
    batch: Batch,
    memory_key: str,
    plan: VersionPlan,
    now: datetime,
    *,
    behind: bool,
    q: decision_rederive.Queueing | None = None,
    hold: bool = False,
) -> bool:
    """Apply `plan` under the decision's lease. The versions it strips are queued for
    their remaining sources first (`decision_rederive.queue`, with `q`), so no stripped
    version is left unqueued; one an earlier attempt queued keeps its row, its tries and
    its spend. The versions settle next (`decision_purge.settle_versions`), so the row
    states none that goes or is stripped. Then the purge, unless the purge of the row
    beside the head waits (`hold`, `_take_beside`), or the mutation tables are behind
    (`behind`) and the plan purges a version or a stripped version's text: for a
    provider's terms the rows derived from the decision first ("Terms causes"), then the
    versions (`decision_purge.purge_versions`), then the versions the remaining sources
    could have stated again noted purged and the queued ones released to the worker,
    which leaves them until then (`decision_rederive.after_purge`). Then the edges, at the
    head version the settle left: those a kept version keeps written `kept` (their quotes
    emptied under a privacy cause), the `kept` or `retired` ones at a document left
    released, and the others at a removed or gone document dropped, or while the purge
    waits emptied of a removed document's words and left for it, counted
    `purge_deferred`, the key named in `batch.purge_waits`. False leaves the key: a purge
    left for a later pass, a derived row left, an edge rewritten since the read."""
    key = batch.key(memory_key)
    if q is not None and plan.rederived:
        await decision_rederive.queue(batch.org, key, plan, q, plan.cause)
    await decision_purge.settle_versions(batch.org, key, plan, row=batch.heads[memory_key])
    deferred = hold or (behind and bool(plan.purged or plan.scrub))
    if deferred:
        batch.purge_waits.add(memory_key)
    else:
        if plan.terms and plan.purged:
            due = due_by(batch, [memory_key], now)
            done = await purge_derived_of(
                batch, [memory_key], cause=plan.cause, due_by=due, purging={memory_key}
            )
            if memory_key not in done:
                return False
        await decision_purge.purge_versions(batch.org, key, plan)
        if q is not None:
            await decision_rederive.after_purge(
                batch.org, key, q, plan.cause, now, head=batch.heads[memory_key]
            )
    head = await _head_now(batch, memory_key)
    if head is None:
        return False
    version = int(head.version)
    kept: dict[tuple[str, str], list[LineageEdge]] = defaultdict(list)
    for k in plan.kept:
        if _unlike(k.edge, k.kept_by, k.cause, version):
            kept[(k.cause, k.kept_by)].append(k.edge)
    for (cause, kept_by), edges in sorted(kept.items()):
        written = await store.set_edge_state(
            edges,
            state="kept",
            cause=cause,
            kept_by=kept_by,
            pass_id=batch.pass_id,
            judged_version=version,
            scrub_text=cause in PRIVACY_CAUSES,
        )
        if written < len(edges):
            return False
    if not await _turn_live(batch, memory_key, list(plan.released), version):
        return False
    if deferred:
        if await _empty_dropped(batch, memory_key, plan):
            batch.counts["purge_deferred"] += 1
        return False
    if plan.dropped:
        await store.drop_edges(batch.org, plan.dropped, wait=True, any_state=True)
    batch.counts["versions_purged"] += len(plan.purged)
    batch.counts["versions_retired"] += len(plan.retired)
    batch.counts["versions_rederiving"] += len(plan.rederived)
    batch.counts["kept"] += bool(kept)
    ref = next(at for at, c in _removals(batch, memory_key).items() if c == plan.cause)
    batch.audit(
        memory_key,
        "versions",
        f"source_removed:{plan.cause}",
        plan.cause,
        ref,
        versions_purged=len(plan.purged),
        versions_retired=len(plan.retired),
        versions_rederiving=len(plan.rederived),
    )
    return True


async def _empty_dropped(batch: Batch, memory_key: str, plan: VersionPlan) -> bool:
    """The plan's dropped edges at a removed document written in their state with its
    cause and no quotes, check flags or speaker, while their drop waits for the purge:
    the decision stays served, so none of them may serve that document's words. False
    when one was rewritten since the read."""
    out = _removals(batch, memory_key)
    groups: dict[tuple[str, str, str], list[LineageEdge]] = defaultdict(list)
    for e in plan.dropped:
        cause = out.get(e.address, "")
        worded = e.quotes or e.check_flags or e.speaker or e.speaker_keys
        if cause in PRIVACY_CAUSES and (worded or e.cause != cause):
            groups[(e.state, e.kept_by, cause)].append(e)
    for (state, kept_by, cause), edges in sorted(groups.items()):
        written = await store.set_edge_state(
            edges, state=state, cause=cause, kept_by=kept_by, pass_id=batch.pass_id, scrub_text=True
        )
        if written < len(edges):
            return False
    return True


async def retire_for_privacy(batch: Batch, deletes: Sequence[tuple[str, Verdict]]) -> set[str]:
    """Phase 1 of each delete, never gated: stamp the key's unmarked live, retired and
    refused edges, own and earlier, with the privacy cause (state, `changed_at` and
    `judged_version` kept), then tombstone a standing head and the row beside it
    (`Batch.beside`), unless a person or a process stands behind that row
    (`_keeps_beside`), so what the purge takes leaves every read at once. Answers the keys
    done; no audit row yet. `privacy_retired` counts a key only when this pass wrote its
    mark or its tombstone, not one waiting on its purge."""
    done: set[str] = set()
    for memory_key, verdict in deletes:
        try:
            marked = await _mark(batch, memory_key, verdict.cause)
            if marked is None:
                continue  # an edge rewritten since the read: decided again next pass
            wrote = marked > 0
            rows = [batch.heads.get(memory_key)]
            if memory_key not in batch.taken and not _keeps_beside(
                batch, memory_key, verdict.cause
            ):
                rows.append(batch.beside.get(memory_key))
            for row in rows:
                if row is not None and row.tombstoned_at is None:
                    await _tombstone(row, cascade_privacy_trace(verdict.cause))
                    wrote = True
            done.add(memory_key)
            if wrote:
                batch.counts["privacy_retired"] += 1
        except AdmissionContendedError:
            continue  # left with its mark
        except Exception as e:  # noqa: BLE001 — one key's failure must not stop the batch
            log.warning("decision_cascade: privacy retire of %s failed: %s", memory_key, e)
            pass_context.note_failure(e, "privacy_retire")
    return done


async def note_gone_whole(batch: Batch, deleted: Sequence[tuple[str, Verdict]]) -> None:
    """For each key of `deleted`, whose delete's phase 1 took it out of every read, the
    versions its remaining sources could have stated again noted purged
    (`decision_rederive.purged_whole`), so the removal's receipt counts them. A key whose
    rows are not written keeps them pending: the worker ends them gone once it finds the
    decision gone."""
    for memory_key, verdict in deleted:
        q = batch.gone_whole.get(memory_key)
        if q is None:
            continue
        try:
            await decision_rederive.purged_whole(
                batch.org,
                batch.key(memory_key),
                q,
                verdict.cause,
                head=batch.heads[memory_key],
            )
        except Exception as e:  # noqa: BLE001 — one key's rows must not stop the batch's purge
            log.warning("decision_cascade: re-derivation rows of %s not ended: %s", memory_key, e)
            pass_context.note_failure(e, "rederive_gone")


async def _mark(batch: Batch, memory_key: str, cause: str) -> int | None:
    """Stamp the key's markable edges that carry neither a privacy cause, `cause` nor the
    orphaned purge's mark with `cause`: that mark already selects the key on every pass
    and deletes it whole. Answers the edges stamped, 0 when every one already carried one;
    None when a write landed on fewer edges than it was given."""
    groups: dict[tuple[str, str], list[LineageEdge]] = defaultdict(list)
    for e in batch.edges[memory_key]:
        if (
            e.state in MARKABLE_STATES
            and e.cause not in PRIVACY_CAUSES
            and e.cause not in (cause, ORPHANED_CAUSE)
        ):
            groups[(e.state, e.kept_by)].append(e)
    stamped = 0
    for (state, kept_by), edges in sorted(groups.items()):
        written = await store.set_edge_state(
            edges, state=state, cause=cause, kept_by=kept_by, pass_id=batch.pass_id
        )
        if written < len(edges):
            return None
        stamped += written
    return stamped


def due_by(batch: Batch, memory_keys: Iterable[str], now: datetime) -> datetime:
    """`PURGE_DUE_BY` after the oldest removal behind the keys: the privacy record that
    gave a key its cause, else its phase-1 tombstone (now for one written this pass),
    else now."""
    stamps: list[datetime] = []
    for memory_key in memory_keys:
        recorded = [
            at
            for e in batch.edges[memory_key]
            if (at := batch.causes.get((memory_key, *e.address), ("", None))[1]) is not None
        ]
        head = batch.heads.get(memory_key)
        if recorded:
            stamps.append(min(as_aware_utc(at) for at in recorded))
        elif (
            head is not None
            and head.tombstoned_at is not None
            and (is_cascade_privacy(head.source_trace))
        ):
            stamps.append(as_aware_utc(head.tombstoned_at))
        else:
            stamps.append(now)
    return min(stamps, default=now) + PURGE_DUE_BY


def _derived_since(edge: Edge, head: MemoryRow) -> bool:
    """The edge was declared no earlier than the head was created, at second precision
    (an edge's write time is whole seconds): a decision key is logical, so an edge declared
    before was derived from an earlier decision at the key."""
    declared = edge.declared or edge.written_at
    return to_naive_utc_second(declared) >= to_naive_utc_second(head.created_at)


async def purge_derived_of(
    batch: Batch,
    memory_keys: Sequence[str],
    *,
    cause: str,
    due_by: datetime,
    purging: Collection[str],
    apart: Collection[str] = (),
) -> set[str]:
    """The keys of `memory_keys` whose derived rows are all gone. A derived row is a row, of
    any identity, at the `from_key` of a counted `derived_from` edge into one of them
    declared no earlier than its head was created, written since that head was (the
    namespace's promoted row included), under the namespace's name or its derived shadow's,
    where a labelled write stores it while its edge stays under the namespace's name: it is
    taken out of every read, then purged under the name that holds it, and the other rows at
    its key under either name stay with what serves them. A derived row's identity under the
    other name whose head there is a move's tombstone (`Held.moved`), the history a move
    left when the row changed names (a labelled write moving it into the shadow), is the
    same memory under the same id: it goes with the row whenever it was written, keeps
    nothing, and is purged before the row, which waits, out of reads, until that history
    reads clean (its mutation runs after the call, and may be held back), so that no later
    pass finds that history with no derived row to find it by; the budget takes or leaves
    the two together, as it does two served rows of one writer and key under both names.
    A memory is audited by its served row, once for both names where both go on one pass,
    on the pass whose purge deleted that row's head; a later pass that finds it again by its
    history while that history's mutation runs purges it again, unaudited. One hop: an edge
    into a derived row is not followed, nor a `depends_on` edge or a run reflection's. The
    extractor's row at a key of `purging` is its own decision's, and one whose own edges
    carry a provider's terms mark is left to its own cascade, which purges what was derived
    from it first: the decisions it derives from wait for it, unless it would wait on them
    in turn (`_waiting_on`). `apart`: the keys of `purging` whose row under the key's other
    name a person or a process keeps (`_keeps_beside`), which stays at its key as a kept
    row: such a key is never taken whole, so its procedure runs, learning candidates and
    suggestions, the key's whichever name holds its row, stay. A key is answered once no
    derived row is found at its edges or every one found reads clean after the purge, and at
    once, with no read, when the batch did not read its head: its derived rows went before
    its own purge started (a retry), or another removal took the head, which leaves what was
    derived from it. A row that did not leave reads (none does once the pass is asked to
    stop), failed, is past the pass's budget of groups, or has rows left keeps its decisions
    for the next pass. The reads that decide what goes are sequential, with the condition
    cache off."""
    headed = [k for k in memory_keys if k in batch.heads]
    if not headed:
        return set(memory_keys)
    with sequential_reads(), decision_reads():
        edges = await operator_edges.edges_into(batch.org, batch.namespace, headed)
    into, since = _followed(batch, edges)
    if not into:
        return set(memory_keys)
    held = await decision_purge.derived_identities(batch.org, batch.namespace, sorted(since))
    # The extractor's row at a key this call purges is that decision's own.
    found = {
        i: h for i, h in held.items() if not (writer_of(i) == EXTRACTOR and key_of(i) in purging)
    }
    derived = [
        i for i, h in sorted(found.items()) if to_naive_utc(h.written_at) >= since[key_of(i)]
    ]
    # The history a move left under a derived row's other name is that row's memory.
    halves = {o for i in derived if (o := other_name(i)) in found and found[o].moved}
    derived = sorted(set(derived) | halves)
    marked = await _terms_marked(batch, [key_of(i) for i in derived if writer_of(i) == EXTRACTOR])
    waiting = marked - await _waiting_on(batch, marked, memory_keys)
    derived = [i for i in derived if not (writer_of(i) == EXTRACTOR and key_of(i) in marked)]
    taken = _within_budget(batch, derived)
    promoted = await shared_repo.promotion_heads(
        batch.org, batch.namespace, [key_of(i) for i in taken if writer_of(i) == SHARED]
    )
    # Read before the purge, which may take a promoted row's source too.
    sources = await _promotion_sources(batch, promoted)
    ready, with_head = await _leave_reads(batch, taken, promoted, cause)
    gone: set[IdentityKey] = set()
    audited: set[str] = set()
    # A purge per name: a labelled write stores a derived row in the derived shadow. What a
    # write records under the namespace's name beside a row of either name goes first, once;
    # each purge keeps what a row staying under either name shares, and audits the heads it
    # deleted, so a later call that fails loses none of them. A move's tombstone keeps
    # nothing: the memory lives on under the other name. The decision's own row under the
    # other name, which a person or a process keeps, stays.
    staying = {other_name((batch.org, *batch.key(k))) for k in apart}
    kept = {i for i in set(found) - set(ready) if not found[i].moved} | staying

    def waits(ident: IdentityKey) -> bool:
        # A row waits until the move's tombstone of its memory under the other name reads
        # clean: that history's mutation may be held back, and the row, out of reads by its
        # cascade tombstone, is found again by the next pass with the history it waits for.
        half = other_name(ident)
        return not found[ident].moved and half in halves and half not in gone

    if ready:
        await decision_purge.purge_key_derived(batch.org, batch.namespace, ready, kept=kept)
    # A call takes the rows of its name that wait for nothing; a row whose tombstone under
    # the other name read clean in a later call goes in a second round (a move back into
    # the namespace's name leaves it in the shadow).
    pending = list(ready)
    called = True
    while called:
        called = False
        for name in key_names(batch.namespace):
            if not (rows := [i for i in pending if i[1] == name and not waits(i)]):
                continue
            called = True
            purged = await decision_purge.purge_derived(
                batch.org,
                name,
                rows,
                kept=kept,
                cause=cause,
                pass_id=batch.pass_id,
                due_by=due_by,
            )
            gone |= purged.confirmed
            done = set(rows)
            pending = [i for i in pending if i not in done]
            _audit_derived(
                batch, purged.deleted & with_head, into, held, sources, cause, audited=audited
            )
    left = {key_of(i) for i in derived if i not in gone} | waiting
    return {k for k in memory_keys if not into.get(k, set()) & left}


def _followed(
    batch: Batch, edges: Iterable[Edge]
) -> tuple[dict[str, set[str]], dict[str, datetime]]:
    """The edges followed (`purge_derived_of`): each decision key's `from_key`s, and each
    `from_key`'s earliest head creation of a decision it derives from, in whole seconds
    (naive UTC), since which a row there is derived."""
    into: dict[str, set[str]] = defaultdict(set)
    since: dict[str, datetime] = {}
    for e in edges:
        head = batch.heads[e.to_key]
        if e.relation == "derived_from" and counted(e) and _derived_since(e, head):
            into[e.to_key].add(e.from_key)
            created = to_naive_utc_second(head.created_at)
            since[e.from_key] = min(created, since.get(e.from_key, created))
    return into, since


async def _terms_marked(batch: Batch, keys: Collection[str]) -> set[str]:
    """Of these extractor keys, those whose own edges carry a provider's terms mark a
    delete has yet to act on (`privacy_marked`): their own cascade purges them, after what
    was derived from them. A keep clears the mark."""
    if not keys:
        return set()
    with sequential_reads(), decision_reads():
        stored = await store.edges_of_decisions(
            batch.org, [batch.key(k) for k in sorted(set(keys))]
        )
    return {
        key[4]
        for key, edges in stored.items()
        if any(privacy_marked(e) and e.cause in TERMS_CAUSES for e in edges)
    }


async def _waiting_on(batch: Batch, marked: set[str], memory_keys: Collection[str]) -> set[str]:
    """Of the `marked` decisions, those that would wait in turn on a key of `memory_keys`:
    one that key derives from, along counted `derived_from` edges through decisions a
    provider's terms mark. Such decisions would each wait for another for good, so none
    holds the others back: each is its own cascade's, as two decisions of one call are.
    One read of the edges and one of the marks per hop; none when no decision is marked."""
    cyclic: set[str] = set()
    seen = set(memory_keys)
    frontier = set(seen)
    while frontier and marked - cyclic:
        with sequential_reads(), decision_reads():
            edges = await operator_edges.counted_edges(batch.org, batch.namespace, sorted(frontier))
        reached = {e.to_key for e in edges if e.relation == "derived_from" and counted(e)} - seen
        seen |= reached
        cyclic |= reached & marked
        frontier = await _terms_marked(batch, reached)
    return cyclic


def _within_budget(batch: Batch, identities: Sequence[IdentityKey]) -> list[IdentityKey]:
    """The rows of the purge groups (`decision_purge.groups_of`, those of the namespace's
    name, then of its derived shadow's) the pass's budget still holds, in identity order:
    a writer with many keys runs several groups, so the last writer taken may give only
    its first keys. Two rows of one writer and key under both names, a derived row and
    its move's tombstone or two served rows of one memory, are taken or left together:
    a tombstone's history never goes while its row is served, and a memory is audited
    once by the pass that takes both. The pass's counts keep what it spent."""
    room = max(0, DERIVED_GROUPS_PER_PASS - batch.counts["derived_groups"])
    pairs = set(identities)
    rows = list(identities)
    while True:
        chosen = [
            (name, writer, keys)
            for name in key_names(batch.namespace)
            for writer, keys in decision_purge.groups_of([i for i in rows if i[1] == name])
        ][:room]
        taken = [(batch.org, name, *writer, k) for name, writer, keys in chosen for k in keys]
        held = set(taken)
        out = {i for i in taken if (pair := other_name(i)) in pairs and pair not in held}
        if not out:
            break
        rows = [i for i in rows if i not in out]
    batch.counts["derived_groups"] += len(chosen)
    return taken


async def _promotion_sources(
    batch: Batch, promoted: Mapping[str, Mapping[str, Any]]
) -> dict[str, str]:
    """The `memory_id` of the row each promoted row, by key, was promoted from (its first
    entry); a key whose source row was not read is left out."""
    candidates = {
        key: promotion_keys(list(row.get("promoted_from") or [])[:1], batch.org, batch.namespace)
        or []
        for key, row in promoted.items()
    }
    every = sorted({c for cs in candidates.values() for c in cs})
    if not every:
        return {}
    found = await memory_rows_by_identity_keys(every, sequential=True, include_tombstoned=True)
    return {
        key: str(source.memory_id)
        for key, cs in candidates.items()
        if (source := next((found[c] for c in cs if c in found), None)) is not None
    }


async def _leave_reads(
    batch: Batch,
    identities: Sequence[IdentityKey],
    promoted: Mapping[str, Mapping[str, Any]],
    cause: str,
) -> tuple[list[IdentityKey], set[IdentityKey]]:
    """Take each row out of every read before its purge: a live memory head by the
    cascade's tombstone, a live promoted row (`promoted`, by key) by a demote under the
    cascade's actor, which writes the tombstone versions of the shared row and its vector.
    The tombstone leaves the key's procedure runs to the purge, which takes the
    procedure's own and keeps those of a row kept at the key. The head read decides the
    tombstone: sequential, with the condition cache off. Answers the rows out of every
    read, and those of them that still have a head or a promoted row, a tombstone
    included, for the purge to delete; the others, and every row after the pass is asked
    to stop, wait for the next pass."""
    own = [i for i in identities if writer_of(i) != SHARED]
    with decision_reads():
        heads = await memory_rows_by_identity_keys(own, sequential=True, include_tombstoned=True)
    out: list[IdentityKey] = []
    headed: set[IdentityKey] = set()
    for ident in identities:
        if pass_context.stop_requested():
            break
        if writer_of(ident) == SHARED:
            row = promoted.get(key_of(ident))
            has_head = row is not None
            if row is not None and row.get("tombstoned_at") is None:
                if not await _quietly(_demote(batch, key_of(ident), cause), "derived_demote"):
                    continue
        else:
            head = heads.get(ident)
            has_head = head is not None
            if head is not None and head.tombstoned_at is None:
                step = _tombstone(head, cascade_privacy_trace(cause), keep_runs=True)
                if not await _quietly(step, "derived_tombstone"):
                    continue
        out.append(ident)
        if has_head:
            headed.add(ident)
    return out, headed


def _audit_derived(
    batch: Batch,
    gone: Collection[IdentityKey],
    into: Mapping[str, set[str]],
    held: Mapping[IdentityKey, Held],
    sources: Mapping[str, str],
    cause: str,
    *,
    audited: set[str],
) -> None:
    """One audit subject per memory whose head the pass's purge deleted, naming the first
    decision, in key order, it was derived from, and that decision's document
    (`Batch.document`): its `memory_id`, or for a promoted row that of the row it was
    promoted from (by key in `sources`; its own id is no memory row's), left out when none
    was read. Each carries that decision's label (`Batch.labelled`), beside the label the
    pass noted of the row itself. A move's tombstone is its memory's history, audited by
    the row it moved, and a `memory_id` in `audited`, which an earlier call of the derived
    purge audited (the same memory's row under the other name), is not audited again; this
    call's join it once it is done, so two rows of one call (a promoted row and its source)
    each get theirs."""
    of_key: dict[str, str] = {}
    for memory_key, from_keys in sorted(into.items()):
        for from_key in from_keys:
            of_key.setdefault(from_key, memory_key)
    subjects = 0
    mine: set[str] = set()
    for ident in sorted(gone):
        if held[ident].moved:
            continue
        decision = of_key[key_of(ident)]
        subject: dict[str, Any] = {
            "action": "deleted",
            "reason": f"derived_from:{cause}",
            "cause": cause,
            **batch.document(decision),
            "pass_id": batch.pass_id,
        }
        if writer_of(ident) == SHARED:
            memory_id = sources.get(key_of(ident))
        else:
            memory_id = held[ident].memory_id
        if memory_id:
            if memory_id in audited:
                continue
            mine.add(memory_id)
            subject["memory_id"] = memory_id
        batch.subjects.append(batch.labelled(decision, subject))
        subjects += 1
    audited |= mine
    batch.counts["derived_deleted"] += subjects
    metrics.record_decision_cascade("derived_deleted", subjects)


async def _demote(batch: Batch, memory_key: str, cause: str) -> None:
    with pipeline_actor(CASCADE_ACTOR):
        await promote.handle_memory_demote(
            MemoryDemoteInput(
                org=batch.org,
                namespace=batch.namespace,
                memory_key=memory_key,
                rationale=f"derived_from:{cause}",
            )
        )


async def _quietly(step: Awaitable[Any], what: str) -> bool:
    """Run one derived row's step: False when it was contended, which the next pass tries
    again, or failed, which is logged and noted."""
    try:
        await step
    except AdmissionContendedError:
        return False
    except Exception as e:  # noqa: BLE001 — one derived row must not keep the others back
        log.warning("decision_cascade: %s failed: %s", what, e)
        pass_context.note_failure(e, what)
        return False
    return True


async def act_deletes(
    batch: Batch, ready: Sequence[tuple[str, Verdict]], now: datetime
) -> list[str]:
    """Phase 2: purge the keys, one call per cause, the keys whose row beside the head a
    person or a process stands behind (`_kept_beside_by`) in a call of their own for each
    reason, which purges the namespace's name alone once that row's history there lost the
    texts the delete takes (`_redact_kept_whole`), and writes that reason to the key's
    `deleted` edges, or a restore the row's `kept` edge records, whatever reason comes
    first, which the lineage worker's residue pass cannot read from the row
    (`_restored_beside`, `decision_purge.purge_decisions`); audit the confirmed ones. For a
    provider's terms the rows derived from the keys go first (`purge_derived_of`), and a key
    whose derived rows are not all confirmed gone waits for the next pass. Answers the keys
    still holding edges that are not deleted (unconfirmed: a mutation still running, or a
    redaction under the other name waiting), or every key of a call that failed."""
    by_cause: dict[tuple[str, str], list[str]] = defaultdict(list)
    for memory_key, verdict in ready:
        kept = _kept_beside_by(batch, memory_key, verdict.cause)
        mark = RESTORED if _restored_beside(batch, memory_key, kept) else kept
        by_cause[(verdict.cause, mark)].append(memory_key)
        if not kept:
            batch.acted_there.add(memory_key)  # its purge takes the row there too
    purging = {memory_key for memory_key, _verdict in ready}
    # The keys whose row under the other name stays: no derived purge takes them whole.
    apart = {k for (_cause, kept), keys in by_cause.items() if kept for k in keys}
    pending: list[str] = []
    for (cause, kept), memory_keys in sorted(by_cause.items()):
        due = due_by(batch, memory_keys, now)
        if cause in TERMS_CAUSES:
            try:
                done = await purge_derived_of(
                    batch, memory_keys, cause=cause, due_by=due, purging=purging, apart=apart
                )
            except Exception as e:  # noqa: BLE001 — the keys keep their mark and are purged later
                log.warning(
                    "decision_cascade: derived purge of %d keys failed: %s", len(memory_keys), e
                )
                pass_context.note_failure(e, "purge_derived")
                pending += memory_keys
                continue
            pending += [k for k in memory_keys if k not in done]
            memory_keys = [k for k in memory_keys if k in done]
        if kept:
            waiting = [k for k in memory_keys if not await _redact_kept_whole(batch, k)]
            pending += waiting
            memory_keys = [k for k in memory_keys if k not in waiting]
        if not memory_keys:
            continue
        keys = [batch.key(k) for k in memory_keys]
        try:
            # The lineage link erase and the holders' sets the purge sends are the cascade's.
            with pipeline_actor(CASCADE_ACTOR):
                confirmed = await decision_purge.purge_decisions(
                    batch.org,
                    keys,
                    cause=cause,
                    pass_id=batch.pass_id,
                    vectors="window",
                    due_by=due,
                    kept_there=(
                        dict.fromkeys(memory_keys, kept) if kept else decision_purge.NONE_KEPT
                    ),
                )
            left: set[str] = set()
            if confirmed < len(keys):
                stored = await store.edges_of_decisions(batch.org, keys)
                left = {
                    k[4] for k, edges in stored.items() if any(e.state != "deleted" for e in edges)
                }
        except Exception as e:  # noqa: BLE001 — the keys keep their mark and are purged later
            log.warning("decision_cascade: purge of %d decisions failed: %s", len(keys), e)
            pass_context.note_failure(e, "purge")
            pending += memory_keys
            continue
        pending += [k for k in memory_keys if k in left]
        for k in memory_keys:
            if k not in left:
                batch.counts["deleted"] += 1
                batch.audit(k, "deleted", f"source_removed:{cause}", cause, batch.first_gone(k))
    return pending


async def _redact_kept_whole(batch: Batch, memory_key: str) -> bool:
    """The redaction, before a delete purges the namespace's name alone, of the history
    of the row beside the head a person or a process keeps (`_keeps_beside`): the delete
    takes the whole decision, so the text of each of its records, in either stage form,
    and of each of its memory versions under the namespace's name leaves that row's
    history there, read from what only the purge deletes, and the row's own text stays in
    either form (`decision_purge.whole_texts`). Answers whether the purge
    may run: False while a version is left there, or when a read or the redaction failed,
    so the key keeps its mark and a later pass redacts and purges it. A version the
    redaction refuses as the row's live head, which only a head written there since the
    read can be, ends the wait, as in a plan's redaction (`_redact_there`)."""
    row = batch.beside[memory_key]
    try:
        texts = await decision_purge.whole_texts(batch.org, batch.key(memory_key), row)
        return not await _redact_kept(
            batch, memory_key, texts.goes, texts.keeping, texts.scrubbed, behind=False
        )
    except Exception as e:  # noqa: BLE001 — one key's failure must not stop the batch's purge
        log.warning(
            "decision_cascade: redaction of %s under the other name failed: %s", memory_key, e
        )
        pass_context.note_failure(e, "redact_other_name")
        return False


class Settled(NamedTuple):
    """What `settle_in_shadow` leaves: the keys of its `taken` whose purge may run, and
    whether a key is left for a later turn (a version left in a kept row's history, or
    rows derived from a decision left)."""

    ready: list[str]
    left: bool


async def settle_in_shadow(
    *,
    org: str,
    namespace: str,
    pass_id: str,
    rows: Mapping[str, MemoryRow],
    kept: Collection[str],
    taken: Mapping[str, str],
    counts: Counter[str],
    here: Collection[str],
    whole: Collection[str],
) -> Settled:
    """What the cascade does before the lineage worker's residue pass purges keys of
    `namespace` whose edges all read `deleted` and whose rows a purge of the namespace's
    name alone left under the key's other name (`decision_residue`); `rows`: each key's row
    there as the pass read it. The history of the row of each key of `kept`, which stays
    under a privacy cause, loses the memory versions there that state a text the extractor
    wrote (`EXTRACTOR_ACTORS`), its own text kept as decided and as proposed
    (`decision_purge.own_forms`, from the row's text: the records went with that purge), as
    a delete's redaction keeps it (`_redact_kept_whole`); for a key of `here`, whose row a
    move stored back under the namespace's name, so do its versions there (`_redact_here`).
    For a key of `whole`, one of `here` a speaker erasure's purge took whole, the history
    under the other name loses every version, the row's own text too (`every`): that purge
    asked for every version there, a person's too. The redaction keeps each version's hash,
    which the author read of the row and `_redact_here` match, and what it scrubs by the
    text is the shadow's, so the row under the namespace's name keeps its text and its
    records. It keeps the key's change requests too, since the row they ask about stays
    (`keep_requests`); the org's cached answers and precedents that list the key go with
    each redaction, as with any (`curation.redact_version`). The rows derived from each key
    of `taken` (key → its purge's cause) under a provider's terms go first
    (`purge_derived_of`), audited naming no document (`_Unaddressed`). Answers the keys of
    `taken` whose purge may run, those not under a provider's terms and those whose derived
    rows are all gone, and whether a key is left."""
    batch = _Unaddressed(
        org=org,
        namespace=namespace,
        pass_id=pass_id,
        heads=rows,
        edges={k: [] for k in [*kept, *taken]},
        live=lambda _ref: False,
        causes={},
        counts=counts,
    )
    left = False
    for k in kept:
        keeping = decision_purge.own_forms(rows[k], ())
        left |= await _redact_kept(
            batch,
            k,
            goes=(),
            keeping=() if k in whole else keeping,
            scrubbed=(),
            behind=False,
            written_by=() if k in whole else EXTRACTOR_ACTORS,
            every=k in whole,
            keep_requests=True,
        )
        if k in here:
            left |= await _redact_here(batch, k, keeping)
    terms = [k for k, cause in taken.items() if cause in TERMS_CAUSES]
    done: set[str] = set()
    try:
        for cause in sorted({taken[k] for k in terms}):
            done |= await purge_derived_of(
                batch,
                [k for k in terms if taken[k] == cause],
                cause=cause,
                due_by=datetime.now(UTC),
                purging=set(terms),
            )
    finally:
        await audit.emit_many(
            "decision.cascade",
            org=org,
            namespace=namespace,
            actor=CASCADE_ACTOR,
            subjects=batch.subjects,
        )
    ready = [k for k in taken if k not in terms or k in done]
    return Settled(ready, left or len(done) < len(terms))


__all__ = [
    "Batch",
    "Settled",
    "act",
    "act_deletes",
    "act_versions",
    "by_version",
    "due_by",
    "judged_whole",
    "note_gone_whole",
    "purge_derived_of",
    "retire_for_privacy",
    "settle_in_shadow",
    "verdict_of",
]
