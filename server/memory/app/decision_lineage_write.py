"""Placement of a mined decision (docs/architecture/decision-lineage.md, Versions and
scopes): before the extractor writes a candidate under its own key, it searches the
extractor's decisions of the candidate's scope, asks the model whether the candidate is
one of them stated again, a change to one, or a different decision, and checks the quotes
the model cites against the source. A restatement adds a lineage edge to the decision; a
change adds a version ordered by said time (the current one, or history when it was said
before the current one), or a proposal when a person or a process stands behind the
current one; a different decision is written as the extractor always writes one. A
document that is one source of a decision and now states it otherwise places its change
onto that decision directly, with no search or model call (`place_change`).

Only the extractor's own decisions are targets: another writer's decision gets no edge,
version or proposal, and costs no model call, and neither does one a person marked wrong
(a Contract no source revives). A decision this document already holds an edge on is
skipped too, so a document mined again never restates itself. Every decision is taken on
the target read again under its review lease, which the cascade, a review and a privacy
purge take as well. Until every live server keeps one record per mined decision with its
people fields (`decision_gates.versions_ready`), every candidate is new.

A decision of another link scope (a namespace of the collection's default answer set
whose own default set lists the collection back, `link_scopes`) is never placed onto: a
candidate written as its own decision is compared with the extractor's decisions there in
one more placement call, and a `same` or `changes` verdict joins the two by a `restates`
or `revises` link, owned by the one said later (`scope_match`). A comparison that could
not be made is deferred as a placement is. That search keeps none of the candidate's
words in the other scope. The closest decisions of a link scope the candidate cannot be
shown, since not every reader of its namespace reads that one, may be shown the
candidate from their own side: once it is written, the run asks the mining of their
documents to compare them again (`ask_compare`), so the two are linked whichever was
mined first.

Mining is a derivation leg (`server.workers.derivation_census.DERIVATION_LEGS`): every row
a candidate writes carries one label, derived from its document's served row and every
decision the model is shown beside it (`CandidateReads`, `decision_label`), so a decision
read under a removal passes the removal on. The model is shown the closest decision found
and each farther one that passes on nothing past it and the document (`_shown`), so no
farther decision keeps the candidate off a closer one; when none of them is its target,
one more call shows it the farther ones left out. A candidate is placed only onto a
decision whose row carries every removal of its document's label and of the other
decisions shown (`_owed`), so its edge, version or proposal, which are served with that
row, reaches no reader the label leaves out. A candidate whose label carries a removal no
link scope holds is joined to no decision of another scope, and a decision there that
carries one the candidate's namespace does not hold is joined to none; the others join the
candidate's label one by one, as long as every reader of the candidate's namespace reads
their namespace (`_scope_shown`), and the candidate then carries the removals reading them
passes on; a decision the run leaves as it is takes none, so it is shown only the
namespaces whose removals it carries. While that label cannot be derived or kept yet, the
comparison waits for the next mining."""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Literal

from fastapi import HTTPException

from server.auth import machines
from server.core import label_scope, naming
from server.core.background import bounded_gather
from server.core.ch import decision_reads, own_write_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import (
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
)
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.addresses import decision_address
from server.knowledge.domain.discussion import TurnMap
from server.memory.api.models_decision import DecisionRecordInput
from server.memory.app import decision_current, decision_gates, decision_lineage, labels
from server.memory.app import decisions as svc
from server.memory.app.decision_versions_read import TEXT_FIELDS
from server.memory.domain import decision_extract as dx
from server.memory.domain import decision_versions
from server.memory.domain.decision_lineage_links import ScopeLink, ScopeRelation
from server.memory.domain.decision_people import People
from server.memory.domain.decision_scope import Scope, scope_value
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.decision_versions import VersionStamp
from server.memory.domain.labels import LabelSet
from server.memory.domain.lineage import (
    EXTRACTOR_AGENT,
    EXTRACTOR_WRITER,
    SUPPORTING_STATES,
    CheckFlag,
    LineageEdge,
    MemoryKey,
    Quote,
    own_edges,
    restore_edge,
)
from server.memory.domain.provenance import DeclaredSourceClass
from server.memory.domain.quote_turns import said_time, speaker_person_keys
from server.memory.domain.search_types import hit_row_key, names_row
from server.memory.domain.trust import row_content_sha256
from server.memory.store import (
    MemoryRow,
    WriterRecord,
    active_decision_records,
    decision_proposals,
    decision_rederivations,
    decision_sources,
    get_by_key,
    live_writer_record,
    memory_rows_by_identity_keys,
)
from server.memory.store.decision_proposals import Proposal
from server.observability.metrics import record_decision_lineage

if TYPE_CHECKING:
    from server.memory.api.models_search import _MemorySearchHit

log = logging.getLogger(__name__)

# not a setting: the extractor's decisions one candidate is compared with
LINEAGE_CANDIDATES: Final = 5
# not a setting: the link scopes one candidate's search reads at once
SCOPES_AT_ONCE: Final = 4
# not a setting: the decisions of other link scopes one written decision asks their own
# mining to compare with it (`ask_compare`), each costing a mining of its document
COMPARE_ASKS: Final = 2

PlacedKind = Literal["restated", "version", "history", "proposal", "deferred"]
# (system prompt, user prompt, the candidate's section) -> the model's reply text, or None
# when the call was lost.
Classify = Callable[[str, str, str], Awaitable[str | None]]
# (the fields of the version an edge supports, its quotes) -> the edge's check flags.
FlagsOf = Callable[[Mapping[str, Any], tuple[Quote, ...]], Awaitable[tuple[CheckFlag, ...]]]


@dataclass(frozen=True, slots=True)
class Placed:
    """What a candidate placed onto a decision became: `restated` (an edge on `key`),
    `version` or `history` (a version of `key`: its new current one, or one said before
    the current one), `proposal` (a change to `key` waiting for a reviewer) or `deferred`
    (left for the source's next mining: the model call was lost or its reply unreadable,
    the target or this document's edge on it moved since it was read, its lease was busy,
    its remaining sources are stating it again after a privacy removal, this document's
    stored edge on it is one a fresh edge never replaces, or the label of the decisions
    found cannot be derived or kept yet)."""

    kind: PlacedKind
    key: str = ""
    # Why a `deferred` candidate waits for a mining of the same revision, which may place
    # it: the model's reply could not be read, its target's lease was busy, the target or
    # this document's edge on it moved since it was read, or a person's restore of the
    # target waits for the cascade's pass to keep it on its edges. '' for every other
    # deferral: a lost model call (the caller reports it), a change before the versions
    # gate, a stored edge a fresh one never replaces, which another mining of the same
    # revision finds again, a label wait, and a target being stated again.
    retry: str = ""
    # The reason the 503 of the decisions' joined label names (`derivation_pending`,
    # `rollout_incomplete`) when it cannot be derived or kept yet: a label wait, which the
    # caller waits out as it waits out its document's (`ExtractReport.label_wait`). ''
    # for any other placement.
    label_wait: str = ""
    # The target's remaining sources are stating a version of it again after a privacy
    # removal (`_rederiving`), which may take until the removal's deadline: a wait the
    # caller settles with no try counted (`ExtractReport.rederive_wait`), placed by a
    # mining of the same revision once the re-derivation ended.
    rederiving: bool = False


_UNREADABLE: Final = "the model's placement reply could not be read"
_BUSY: Final = "its review lease was busy"
_MOVED: Final = "it moved since it was read"
_EDGE_MOVED: Final = "this document's edge on it moved since it was read"
_RESTORING: Final = "a person's restore of it waits for the cascade's pass"
_UNSEARCHED: Final = "a link scope could not be searched"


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
    # The keys this document holds an edge on, in any state but deleted, and those its
    # run already handled: never a target.
    cited: Collection[str]
    # The model call that classifies a candidate; None places nothing but a change onto a
    # decision this document is a source of (`place_change`).
    classify: Classify | None
    # The versions gate (`decision_gates.versions_ready`), read once a run: every live
    # server keeps one record per mined decision and serves the email and issue origins.
    widened: bool
    # The check flags of this document's edge, as a mined edge of its origin gets them
    # (a meeting's words to check against the recording); None: the edge carries none.
    check_flags: FlagsOf | None = None
    # The removals each decision mined from the source carries: a target's row carries
    # every one (`carries`).
    removals: frozenset[str] = frozenset()
    # The source's turn map, which names the person keys of a quote's speaker; None for a
    # source with none.
    turn_map: TurnMap | None = None
    # The document's served row, which its decisions' label is derived from with the
    # decisions read beside it (`decision_label`); None for a source with no stored row.
    head: labels.SourceRef | None = None


@dataclass(frozen=True, slots=True)
class _Found:
    key: str
    memory_id: str
    # The active record the model judged against; '' for a change placed with no verdict,
    # which takes the current version as it finds it.
    record_id: str
    statement: str
    similarity: float
    # Its row as read, whose label the candidate's joins once the model is shown it.
    row: MemoryRow
    # The namespace that stores it and when its current version was said; `ref`: the id
    # the model names a decision of another scope by, since two scopes may hold one key.
    namespace: str = ""
    said_at: datetime | None = None
    ref: str = ""

    @property
    def call_id(self) -> str:
        """The id the placement call names it by."""
        return self.ref or self.key


@dataclass(frozen=True, slots=True)
class ScopeMatch:
    """A decision of another scope that a candidate written as its own decision states
    again (`restates`) or changes (`revises`): the later-said of the two owns `link`, to
    the earlier-said one."""

    owner_namespace: str
    owner_key: str
    link: ScopeLink


@dataclass(frozen=True, slots=True)
class LabelWait:
    """A comparison with the link scopes whose joined label cannot be derived or kept yet:
    `reason` is the one its 503 names (`derivation_pending`, `rollout_incomplete`)."""

    reason: str


@dataclass(frozen=True, slots=True)
class ScopeCompared:
    """What `scope_match` found for a candidate: the decision of another scope it states
    again or changes, a label wait, or why the comparison could not be made (`match`; None
    for no decision to link), and the decisions found in the scopes it could not be shown,
    as not every reader of its namespace reads them, most similar first (`unseen`)."""

    match: ScopeMatch | LabelWait | str | None = None
    unseen: tuple[MemoryRow, ...] = ()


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


def carries(row: MemoryRow, removals: Collection[str]) -> bool:
    """Whether the decision `row` carries every one of `removals`, so each reader it serves
    passes them: a source whose decisions carry them may add to it."""
    return not removals or set(removals) <= set(row.reach_removed)


def label_removals(label: LabelSet | None) -> frozenset[str]:
    """The removals of `label`; none for no label."""
    return frozenset(label.reach_removed) if label else frozenset()


def _foreign(removals: Collection[str], namespaces: Collection[str]) -> bool:
    """Whether one of `removals` is held by a namespace other than `namespaces`."""
    return any(label_scope.removal_parts(r)[0] not in namespaces for r in removals)


@dataclass(slots=True)
class CandidateReads:
    """The decisions one candidate's placement and cross-scope search showed the model, and
    the label each row the candidate writes carries: derived from its document's served
    row and every one of them (`decision_label`), the document's own (`label`, None when it
    drops no namespace) while none of them passes on more."""

    label: LabelSet | None
    rows: list[labels.SourceRef] = field(default_factory=list)

    @property
    def removals(self) -> frozenset[str]:
        """The removals of `label`."""
        return label_removals(self.label)

    def sources(self, head: labels.SourceRef | None) -> list[labels.SourceRef]:
        """What `label` is derived from: the document's served row `head` (None for a
        source with no stored row) and the decisions read."""
        return [head, *self.rows] if head is not None else list(self.rows)

    def read(self, rows: Sequence[labels.SourceRef], label: LabelSet | None) -> None:
        """`rows` are shown to the model: the candidate's rows take `label`, joined with them."""
        self.rows += rows
        self.label = label


@dataclass(frozen=True, slots=True)
class _Unshown:
    """Why the decisions found for a candidate are not shown to the model: their joined
    label names a namespace or is refused (`wait` ''), or cannot be derived or kept yet
    (`wait`: the reason its 503 names, a label wait)."""

    wait: str = ""


async def decision_label(
    org: str, target: str, sources: Sequence[labels.SourceRef]
) -> LabelSet | None:
    """The label of a decision mined into `target` from the stored rows `sources` (its
    document's served row and the decisions read beside it), through the computation every
    worker-side leg reaches (`labels.derive_label`): None when it drops no namespace, and
    as derived when it names one (`stored_apart`), for the caller to refuse, since a
    decision's record is kept only in the namespace itself. Raises what `derive_label`
    raises, and 503 `rollout_incomplete` for removals until every live build keeps them on
    a decision's record (`decision_gates.removals_ready`): an older build's rewrite of the
    decision writes its record without them."""
    label = await labels.derive_label(org, target, sources)
    if label.stored_apart:
        return label
    if not label.reach_removed:
        return None
    if not await decision_gates.removals_ready():
        raise machines.rollout_refusal()
    return label


async def _joined(
    ctx: PlaceContext, reads: CandidateReads, rows: Sequence[labels.SourceRef]
) -> LabelSet | _Unshown | None:
    """The label of the candidate's rows once the model is shown `rows` too: `reads.label`
    while each passes on nothing the document's row and the decisions read before do not
    (`_covered`), else the one derived from all of them (`decision_label`). A label that
    cannot be computed or stored yet is a wait; one that names a namespace, or is refused,
    leaves `rows` unread."""
    seen = reads.sources(ctx.head)
    if _covered(rows, seen):
        return reads.label
    try:
        label = await decision_label(ctx.org, ctx.scope.store, [*seen, *rows])
    except LoomServerError as e:
        return _Unshown(str(e.extra.get("reason") or e.code) if e.status_code == 503 else "")
    if label is not None and label.stored_apart:
        return _Unshown()
    return label


def _covered(rows: Sequence[labels.SourceRef], seen: Sequence[labels.SourceRef]) -> bool:
    """Whether each of `rows` passes on nothing `seen` does not: its namespace's home is
    one of theirs and its label's entries and removal holders are among theirs
    (`labels.evidence_of`), so a label derived from `seen` stays as it is with it."""
    homes = {naming.target_of(str(r.namespace)) for r in seen}
    held = set().union(*map(labels.evidence_of, seen))
    return all(
        naming.target_of(str(r.namespace)) in homes and held.issuperset(labels.evidence_of(r))
        for r in rows
    )


def _shown(
    found: Sequence[_Found], seen: Sequence[labels.SourceRef]
) -> tuple[list[_Found], list[_Found]]:
    """The found decisions the model is shown first beside a candidate whose label is
    derived from `seen`, and those left for a second call: shown are the closest (the
    decision under the candidate's own key when there is one) and each other that passes
    on nothing it and `seen` do not (`_covered`). A farther decision that would add a
    removal is left for later, so it never keeps the candidate off a closer one that lacks
    the removal."""
    first, *rest = found
    anchor = [*seen, first.row]
    shown: list[_Found] = [first]
    later: list[_Found] = []
    for f in rest:
        (shown if _covered([f.row], anchor) else later).append(f)
    return shown, later


def _owed(
    hit: _Found, shown: Sequence[_Found], before: frozenset[str], joined: LabelSet | None
) -> frozenset[str]:
    """The removals the decision `hit`, one of `shown` (every decision the model was shown
    beside the candidate), must carry for the candidate to be placed onto it: those its
    label held before the model was shown them (`before`), and each removal of its
    `joined` label that another decision shown passes on. What `hit` alone passes on, its
    own readers already pass, whatever rule the label names for it now."""
    others = set().union(*(labels.evidence_of(f.row) for f in shown if f is not hit))
    return before | {r for r in label_removals(joined) if label_scope.removal_holder(r) in others}


def _texts(inp: DecisionRecordInput) -> dict[str, Any]:
    """The candidate's text fields, those a stored version reads (`TEXT_FIELDS`)."""
    return {f: getattr(inp, f) for f in TEXT_FIELDS}


@dataclass(slots=True)
class CandidateHits:
    """The decision rows of `namespace` closest by meaning to the candidate `inp`, read
    when first asked for: every writer's (`rows`), enough for `top_k` keys and for the
    placement's, of which the extractor's restatement check takes the frozen ones and the
    placement the extractor's (`extractors`), so a candidate is searched once unless
    other writers' decisions fill that search. `rolling`: the candidate was mined from a
    rolling source's copy (`rolling.marked`, or the source's window the run read), so the
    search's trace row and query node keep none of its words."""

    org: str
    namespace: str
    inp: DecisionRecordInput
    top_k: int
    rolling: bool
    _hits: list[_MemorySearchHit] | None = field(default=None, init=False, repr=False)
    _own: list[_MemorySearchHit] | None = field(default=None, init=False, repr=False)

    def _fetch(self) -> int:
        from server.memory.app.search.scoring import per_key_fetch

        return per_key_fetch(max(self.top_k, LINEAGE_CANDIDATES))

    async def rows(self) -> list[_MemorySearchHit]:
        """Every writer's hits, most similar first."""
        if self._hits is None:
            self._hits = await _decision_hits(
                self.org,
                self.namespace,
                self.inp,
                agent="*",
                top_k=self._fetch(),
                rolling=self.rolling,
            )
        return self._hits

    async def extractors(self, skip: Collection[str]) -> list[_MemorySearchHit]:
        """The hits that may be the extractor's decisions, outside the keys `skip`, most
        similar first: those of `rows` the search read as the extractor's or read no
        writer of. When `rows` came back full with fewer than `LINEAGE_CANDIDATES` such
        keys, other writers' decisions may have crowded the extractor's out of it, and a
        search of the extractor's rows alone, made once, answers instead."""
        from server.memory.app.search.scoring import per_key_fetch

        rows = await self.rows()
        ours = _extractors(rows, skip)
        if len(rows) < self._fetch() or len({h.memory_key for h in ours}) >= LINEAGE_CANDIDATES:
            return ours
        if self._own is None:
            fetch = per_key_fetch(LINEAGE_CANDIDATES + len(skip))
            self._own = await _decision_hits(
                self.org,
                self.namespace,
                self.inp,
                agent=EXTRACTOR_AGENT,
                top_k=fetch,
                rolling=self.rolling,
            )
        return _extractors(self._own, skip)


def _extractors(hits: Sequence[_MemorySearchHit], skip: Collection[str]) -> list[_MemorySearchHit]:
    """The `hits` outside the keys `skip` that the search read as the extractor's rows, or
    read no writer of (the record read judges those)."""
    out = []
    for h in hits:
        row = hit_row_key(h)
        if h.memory_key not in skip and (
            not names_row(h) or (row.agent, row.user_id, row.session_id) == EXTRACTOR_WRITER
        ):
            out.append(h)
    return out


async def _decision_hits(
    org: str, namespace: str, inp: DecisionRecordInput, *, agent: str, top_k: int, rolling: bool
) -> list[_MemorySearchHit]:
    """Up to `top_k` decision rows of `namespace` closest by meaning to the candidate
    `inp`, most similar first, of `agent` ('*' for every writer's), from `memory.search`
    by cosine alone. A row an instruction file carries counts: the search decides a
    write. `rolling` is `CandidateHits.rolling`."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import handle_memory_search
    from server.memory.domain.request_repo import without_request_repo

    search = MemorySearchInput(
        org=org,
        namespace=namespace,
        agent=agent,
        query=memory_value(_texts(inp), proposed=inp.stage == "proposed"),
        top_k=top_k,
        memory_type="decision",
        namespace_scope="this",
        auto_touch=False,
        # Cosine alone: a caller compares the similarity to a cosine floor or asks the
        # model next, and the run pays for no rerank or HyDE.
        search_mode="semantic",
        rerank="none",
        hyde=False,
        retrieval_budget="fast",
    )
    # The query is the decision's text: its trace row stores the decision's class, and
    # the text only when the document cannot be a rolling copy.
    search._query_class = inp.source_class or "derived"
    search._query_storable = not rolling
    with without_request_repo():
        res = await handle_memory_search(search)
    return list(res.results)


async def place_candidate(
    ctx: PlaceContext,
    inp: DecisionRecordInput,
    quotes: tuple[Quote, ...],
    people: People | None,
    hits: CandidateHits,
    reads: CandidateReads,
    *,
    key: str,
    names: Sequence[str] = (),
) -> Placed | None:
    """Place the candidate `inp` (its located `quotes`, outcome first, the `people` the
    extractor checked against them and the entity `names` they write) among the
    extractor's decisions of its scope, the one at its `key` and those of its `hits`; None
    when it is new: the caller writes it under `key`, with the label of `reads`. The
    decisions found that the model is shown (`_shown`) join the candidate's label first
    (`_joined`), and the candidate is placed only onto one whose row carries every removal
    it owes (`_owed`):
    a label that cannot be derived or kept yet defers the candidate as a label wait, and
    one a decision cannot carry leaves it compared with none, new. When the model names
    none of them as the target, a second call shows it the farther decisions `_shown` left
    out, which join the label in turn, so a candidate that restates one of them is not
    written beside it. A decision found whose remaining sources are stating a version of
    it again after a privacy removal (`_rederiving`) defers the candidate, with no model
    call, as a wait for a mining of the same revision: only that call names the decision
    the candidate goes onto, and a placement onto one being stated again waits anyway."""
    classify = ctx.classify
    if not ctx.widened or classify is None:
        return None
    found = await _search(ctx, key, hits)
    if not found:
        return _counted(None)
    if held := await _rederiving(ctx.org, found):
        return _counted(Placed("deferred", held, rederiving=True))
    before = reads.removals
    first, later = _shown(found, reads.sources(ctx.head))
    shown: list[_Found] = []
    for batch in (first, later):
        if not batch:
            break
        rows = [f.row for f in batch]
        joined = await _joined(ctx, reads, rows)
        if isinstance(joined, _Unshown):
            return _counted(Placed("deferred", label_wait=joined.wait) if joined.wait else None)
        reads.read(rows, joined)
        shown += batch
        owed = {f.call_id: _owed(f, shown, before, joined) for f in batch}
        verdict = await _classify(ctx, classify, inp, quotes, batch, owed=owed)
        if isinstance(verdict, str):
            return _counted(Placed("deferred", retry=verdict))
        if verdict is not None:
            kind, hit = verdict
            removals = owed[hit.call_id]
            return _counted(await _place(ctx, hit, kind, inp, quotes, people, names, removals))
    return _counted(None)


async def place_change(
    ctx: PlaceContext,
    row: MemoryRow,
    inp: DecisionRecordInput,
    quotes: tuple[Quote, ...],
    people: People | None,
    *,
    names: Sequence[str] = (),
) -> Placed:
    """Place what this document now states of the decision `row`, of which it is one
    source and no longer states what it stated, as a change to it: a version by said time
    or a proposal, with no search or model call. Before the versions gate holds, it is
    deferred, and so is a decision being stated again after a privacy removal
    (`_rederiving`), as a wait, before its review lease is asked for."""
    if not ctx.widened:
        return Placed("deferred", row.memory_key)
    hit = _Found(row.memory_key, str(row.memory_id), "", "", 1.0, row)
    if await _rederiving(ctx.org, [hit]):
        return _counted(Placed("deferred", hit.key, rederiving=True))
    return _counted(await _place(ctx, hit, "changes", inp, quotes, people, names, ctx.removals))


async def link_scopes(org: str, scope: Scope) -> list[str] | None:
    """The namespaces, besides the candidate's own, whose decisions a candidate is joined
    to by a link and never placed onto: those of its collection's default answer set whose
    own default set lists the collection back. Each set is an admin's choice of its own
    namespace, never checked against the writer's reach, so a namespace is a link scope
    only when the admins of both chose each other. Two reads, once a run; None when they
    could not be read, which leaves every comparison to a later mining. They decide where
    links are written: decision statements. A per-item decision has none: a link it owned
    would show a reader of its item a decision of another scope, and one owned by the
    other decision would name the per-item one to readers its item's list does not
    admit."""
    from server.identity.app import answer_defaults

    if scope.per_item:
        return []
    home = scope.store
    try:
        with decision_reads():
            listed = [ns for ns in await answer_defaults.stored(org, home) if ns != home]
            back = await answer_defaults.stored_sets(org, listed) if listed else {}
    except Exception as e:  # noqa: BLE001 — scopes that cannot be read defer the comparisons
        log.warning("decision placement: link scopes of %s unread: %s", home, e)
        return None
    return [ns for ns in listed if home in back.get(ns, ())]


def compares_scopes(ctx: PlaceContext) -> bool:
    """Whether `scope_match` may compare a candidate of `ctx` with the decisions of other
    link scopes: past the versions gate, with a model call. It then compares one whose
    label carries only removals the link scopes hold."""
    return ctx.widened and ctx.classify is not None


async def scope_match(
    ctx: PlaceContext,
    memory_key: str,
    inp: DecisionRecordInput,
    quotes: tuple[Quote, ...],
    scopes: Sequence[str],
    reads: CandidateReads,
    *,
    said_at: datetime | None = None,
    fixed_removals: Collection[str] | None = None,
) -> ScopeCompared:
    """The decision of another link scope of `scopes` (`link_scopes`) that the decision
    `memory_key` states again or changes, as one placement call judges the extractor's
    decisions there closest by meaning to `inp`, its current version, and which of the two
    owns the link: the one whose current version was said later, `memory_key` on a tie.
    `inp` is the candidate the caller writes as its own decision, said when its `quotes`
    were, or, with `said_at`, the active version of a decision compared again, said then.
    The model is shown only the decisions of namespaces every reader of the candidate's
    reads (`_scope_shown`), and the candidate's rows then carry the joined label
    (`reads`): the removals of those namespaces, which every reader of the candidate's
    reads now. `fixed_removals`: the removals of a decision the run leaves as it is (None
    for one it writes), which never takes another, so it is shown only the namespaces
    whose removals it carries already. A `LabelWait` when that label cannot be derived or
    kept yet: nothing is shown, and the caller sends no set of the candidate, so its next
    mining compares it again. No match when there is none, before the versions gate, for
    a source that places nothing, for a candidate whose label carries a removal no
    namespace of `scopes` holds (one they hold does not count: comparing with them passes
    it on again) and when no decision found is of such a namespace; with no scope, no
    search and no call. A comparison that could not be made answers why, as `_classify`
    does, so a mining of the same revision makes it: '' for a lost call, which `classify`
    reports, else that a scope could not be searched or the reply could not be read.
    Nothing is written in another scope, and no text of the candidate is kept there: the
    link is the caller's to send once the candidate is written. With the answer come the
    decisions found in the namespaces whose decisions the candidate cannot be shown
    (their join names a namespace or is refused): a mining of their own namespace may be
    shown the candidate, and `ask_compare` asks it to compare them again once the
    candidate is written."""
    classify = ctx.classify
    if classify is None or not compares_scopes(ctx) or not scopes:
        return ScopeCompared()
    if _foreign(reads.removals, scopes):
        return ScopeCompared()
    found = await _search_scopes(ctx.org, ctx.scope.store, inp, scopes)
    if found is None:
        return ScopeCompared(_UNSEARCHED)
    if not found:
        return ScopeCompared()
    shown = await _scope_shown(ctx, reads, found, fixed_removals)
    if isinstance(shown, _Unshown):
        return ScopeCompared(LabelWait(shown.wait))
    unseen = tuple(f.row for f in found if f.namespace in shown.unseen)
    if not shown.hits:
        return ScopeCompared(None, unseen)
    reads.read([f.row for f in shown.hits], shown.label)
    verdict = await _classify(ctx, classify, inp, quotes, shown.hits)
    if not isinstance(verdict, tuple):
        return ScopeCompared(verdict, unseen)
    kind, hit = verdict
    relation: ScopeRelation = "restates" if kind == "same" else "revises"
    said = as_aware_utc(said_at or said_time(quotes, ctx.item_time) or utc_now())
    namespace = ctx.scope.store
    if hit.said_at is not None and hit.said_at > said:
        link = ScopeLink(relation, decision_address(namespace, memory_key))
        return ScopeCompared(ScopeMatch(hit.namespace, hit.key, link), unseen)
    link = ScopeLink(relation, decision_address(hit.namespace, hit.key))
    return ScopeCompared(ScopeMatch(namespace, memory_key, link), unseen)


async def ask_compare(org: str, namespace: str, asks: Mapping[str, Sequence[MemoryRow]]) -> None:
    """Ask the mining of other link scopes to compare their decisions with the extractor's
    decisions of `namespace` written now (key -> the decisions of other scopes its
    comparison could not be shown, most similar first, `ScopeCompared.unseen`), so the
    comparison runs from the side that may be shown both and the later-said decision owns
    the link, whichever was mined first. An ask costs a whole mining of the other
    decision's document at its revision, billed to its source's budget. So an ask goes
    only where the written decision's row, read once, would be found and shown to that
    mining (`_shown_to`), for the `COMPARE_ASKS` closest of those decisions at most, and
    only to the document that mining may revise the decision from (`_asked_documents`).
    Each such document's next mining compares the decision again
    (`decision_mining.ask_compare`). None is sent before every live process keeps the
    asks (`mining.COMPARE_ASKS_MIGRATION`). Raises what a read or the write raises, the
    503 of a label that cannot be derived or kept yet included."""
    from server.core import instances
    from server.knowledge.app import decision_mining
    from server.knowledge.domain.mining import COMPARE_ASKS_MIGRATION

    if not asks or not await instances.fleet_at_cached(COMPARE_ASKS_MIGRATION):
        return
    idents = {k: (org, namespace, *EXTRACTOR_WRITER, k) for k in asks}
    with decision_reads(), own_write_reads():
        written = await memory_rows_by_identity_keys(list(idents.values()), sequential=True)
    wanted: dict[MemoryKey, MemoryRow] = {}
    for key, others in sorted(asks.items()):
        if (row := written.get(idents[key])) is None:
            continue
        seen = {ns: await _shown_to(org, ns, row) for ns in sorted({o.namespace for o in others})}
        shown = [o for o in others if seen[o.namespace]][:COMPARE_ASKS]
        wanted |= {decision_lineage.memory_key_of(o): o for o in shown}
    docs = await _asked_documents(org, wanted)
    for other, asked in sorted(docs.items()):
        await decision_mining.ask_compare(org, other, sorted(asked))


async def _asked_documents(
    org: str, wanted: Mapping[MemoryKey, MemoryRow]
) -> dict[str, set[tuple[str, str, str]]]:
    """namespace -> (document namespace, address, key) of the document whose mining may
    revise each decision of `wanted`, so that it takes the removals a comparison passes
    on: its one source (its live edge names no version), with no person or process
    standing behind it (`decision_lineage.frozen_by`: pinned, attested, edited, with an
    outcome or restored). A decision with several sources, a frozen one and one whose
    author was not read are left as they are by that mining, so a comparison made again
    would be shown nothing new: none is asked for."""
    if not wanted:
        return {}
    by_namespace: dict[str, list[MemoryRow]] = {}
    for (namespace, *_writer, _key), row in wanted.items():
        by_namespace.setdefault(namespace, []).append(row)
    with decision_reads():
        edges = await decision_sources.edges_of_decisions(org, list(wanted))
        authors = {
            ns: await decision_sources.content_authors(
                org, ns, [(r.memory_key, row_content_sha256(r)) for r in rows]
            )
            for ns, rows in sorted(by_namespace.items())
        }
    docs: dict[str, set[tuple[str, str, str]]] = {}
    for decision, row in wanted.items():
        namespace, *_writer, key = decision
        if (author := authors[namespace].get(key)) is None:
            continue
        own = own_edges(str(row.memory_id), edges.get(decision, []))
        if decision_lineage.frozen_by(row, restore_edge(own), content_author=author):
            continue
        for e in own:
            if e.state == "live" and not e.record_ids:
                docs.setdefault(namespace, set()).add((e.doc_namespace, e.source_uri, key))
    return docs


async def _shown_to(org: str, namespace: str, row: MemoryRow) -> bool:
    """Whether a candidate mined into `namespace` may be shown the decision `row`: its
    search of the row's namespace keeps the row, which carries no removal another
    namespace than `namespace` holds (`_scope_found`), and the label derived from the row
    there names no namespace and is not refused (`decision_label`). Raises the 503 of a
    label that cannot be derived or kept yet: a wait, for which the run holds the
    candidate's link back, so its next mining asks again."""
    if _foreign(row.reach_removed, (namespace,)):
        return False
    try:
        label = await decision_label(org, namespace, [row])
    except LoomServerError as e:
        if e.status_code == 503:
            raise
        return False
    return label is None or not label.stored_apart


async def _search_scopes(
    org: str, own: str, inp: DecisionRecordInput, scopes: Sequence[str]
) -> list[_Found] | None:
    """The extractor's decisions of the namespace scope of each of `scopes` closest by
    meaning to the candidate of the namespace `own`, most similar first; the scopes are
    searched together, `SCOPES_AT_ONCE` at a time. None when a scope could not be
    searched: it may hold the decision the candidate states."""
    found = await bounded_gather(
        SCOPES_AT_ONCE, (_scope_found(org, ns, own, inp) for ns in scopes), return_exceptions=True
    )
    hits: list[_Found] = []
    for namespace, got in zip(scopes, found, strict=True):
        if isinstance(got, BaseException):
            log.warning("decision placement: link scope %s unread: %s", namespace, got)
            return None
        hits += got
    hits.sort(key=lambda f: f.similarity, reverse=True)
    return hits


@dataclass(frozen=True, slots=True)
class _ScopeShown:
    """The decisions of other scopes the model is shown beside a candidate (`hits`), the
    candidate's label once it is shown them, and the namespaces whose decisions it cannot
    be shown, as not every reader of its namespace reads them (`unseen`)."""

    hits: list[_Found]
    label: LabelSet | None
    unseen: frozenset[str]


async def _scope_shown(
    ctx: PlaceContext,
    reads: CandidateReads,
    found: Sequence[_Found],
    fixed_removals: Collection[str] | None,
) -> _ScopeShown | _Unshown:
    """The decisions of other scopes `found` (most similar first) the model is shown beside
    the candidate, `LINEAGE_CANDIDATES` at most, each named by its place in that order,
    with the candidate's label once it is shown them. They join the label one by one, in
    that order (`_joined`, which derives none for a decision that passes on nothing new),
    so no label is derived for a decision past the cap. A decision whose join names a
    namespace (not every reader of the candidate's reads it) or is refused, or adds a
    removal outside `fixed_removals` (those of a row the run leaves as it is; None for one
    it writes), is left out with the rest of its namespace's, so they keep the candidate
    off no decision of another namespace; the namespace is `unseen` in the first two
    cases. A label that cannot be derived or kept yet is a wait for all of them
    (`_Unshown`)."""
    fixed = None if fixed_removals is None else frozenset(fixed_removals)
    trial = CandidateReads(reads.label, list(reads.rows))
    shown: list[_Found] = []
    left_out: set[str] = set()
    unseen: set[str] = set()
    for f in found:
        if len(shown) == LINEAGE_CANDIDATES:
            break
        if f.namespace in left_out:
            continue
        joined = await _joined(ctx, trial, [f.row])
        if isinstance(joined, _Unshown):
            if joined.wait:
                return joined
            unseen.add(f.namespace)
            left_out.add(f.namespace)
            continue
        if fixed is not None and not label_removals(joined) <= fixed:
            left_out.add(f.namespace)
            continue
        trial.read([f.row], joined)
        shown.append(replace(f, ref=f"d{len(shown) + 1}"))
    return _ScopeShown(shown, trial.label, frozenset(unseen))


async def _scope_found(
    org: str, namespace: str, own: str, inp: DecisionRecordInput
) -> list[_Found]:
    """The extractor's namespace-scope decisions of `namespace` closest by meaning to the
    candidate of the namespace `own` (`_found_in`), but for one that carries a removal
    another namespace than `own` holds: such a decision is joined to no decision of
    another scope. A removal `own` holds passes on nothing to a row there."""
    from server.memory.app.search.scoring import per_key_fetch

    # The search runs in the other scope: its trace row keeps none of the candidate's words.
    hits = await _decision_hits(
        org,
        namespace,
        inp,
        agent=EXTRACTOR_AGENT,
        top_k=per_key_fetch(LINEAGE_CANDIDATES),
        rolling=True,
    )
    similarity: dict[str, float] = {}
    for h in _extractors(hits, ()):
        similarity.setdefault(h.memory_key, h.similarity)
    return await _found_in(
        org,
        namespace,
        similarity,
        scope="",
        eligible=lambda row: not _foreign(row.reach_removed, (own,)),
    )


async def _found_in(
    org: str,
    namespace: str,
    similarity: Mapping[str, float],
    *,
    scope: str,
    first: str = "",
    eligible: Callable[[MemoryRow], bool] | None = None,
) -> list[_Found]:
    """The decisions a candidate may be placed onto, or joined to, in `namespace`: the
    extractor's active decisions of the scope value `scope` among the keys of
    `similarity` (key -> its row's similarity, closest first) whose row a person did not
    mark wrong and `eligible` keeps (any, when None), `first` when it is one, then the
    `LINEAGE_CANDIDATES` closest others, most similar first, each with when its current
    version was said (its ingest time when it stores none). The rows are read and kept
    before the cut, so a decision that can be no target takes no place of one that can."""
    if not similarity:
        return []
    held = {
        r.memory_key: r
        for r in await active_decision_records(org, namespace, list(similarity))
        if r.identity == EXTRACTOR_WRITER
        and scope_value(svc.parse_record_json(r.record_json)) == scope
    }
    rows = await memory_rows_by_identity_keys(
        [(org, namespace, *EXTRACTOR_WRITER, k) for k in held], sequential=True
    )
    usable = {
        k: row
        for k in held
        if (row := rows.get((org, namespace, *EXTRACTOR_WRITER, k))) is not None
        and row.status != "rejected"
        and (eligible is None or eligible(row))
    }
    keys = [first] if first in usable else []
    keys += [k for k in similarity if k != first and k in usable][:LINEAGE_CANDIDATES]
    found = [
        _Found(
            k,
            str(usable[k].memory_id),
            str(held[k].record_id),
            dx.stored_statement(svc.parse_record_json(held[k].record_json)),
            similarity[k],
            usable[k],
            namespace=namespace,
            said_at=as_aware_utc(held[k].valid_at or held[k].created_at),
        )
        for k in keys
    ]
    return sorted(found, key=lambda f: f.similarity, reverse=True)


def _restore_unkept(read: _Target, here: LineageEdge | None) -> bool:
    """Whether a person's restore the served target's own edges mark waits for the cascade's
    next pass: none of them is kept for it yet, every one `retired`, or this document's edge
    is one of them, `retired`. The pass keeps the restore on the edges at gone documents and
    turns those at live ones live (R8); placed before it, a `live` edge of this document
    would take the restore with it, and a change would write over the text the person
    restored."""
    if not decision_lineage.served(read.row):
        return False
    own = [e for e in read.edges if e.memory_id == str(read.row.memory_id)]
    return restore_edge(own) is None or (here is not None and here.state == "retired")


def _counted[P: Placed | None](placed: P) -> P:
    record_decision_lineage("new" if placed is None else placed.kind)
    return placed


async def _place(
    ctx: PlaceContext,
    hit: _Found,
    kind: Literal["same", "changes"],
    inp: DecisionRecordInput,
    quotes: tuple[Quote, ...],
    people: People | None,
    names: Sequence[str],
    removals: Collection[str],
) -> Placed:
    """The candidate placed onto `hit`, whose row must carry `removals` (`_owed`), under its
    review lease, as `kind` says: a restatement, or a change by said time
    (`decision_versions.place`), whose version or proposal is audited once written, the
    audit row saying whether this document's edge then landed. A busy lease defers it, and
    so does a stored edge of this document that a fresh one never replaces, before anything
    is written, and so does a person's restore of the target the cascade has yet to keep on
    its edges (`_restore_unkept`), for a mining of the same revision once it has. An edge
    that did not land defers it too: a version or proposal written before it then rests on
    no edge of this document, which the retire step or the next mining settles. A target
    whose remaining sources are stating it again (`_rederiving`), read under its lease,
    defers it as a wait. A lease lost while its writes ran goes up, and so does a version or
    a proposal the blacklist refuses."""
    from server.memory.app.decision import version_payload
    from server.memory.app.decision_review import review_lease

    said = as_aware_utc(said_time(quotes, ctx.item_time) or utc_now())
    async with contextlib.AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(review_lease(ctx.org, hit.memory_id))
        except OverloadedError:
            return Placed("deferred", hit.key, _BUSY)
        if await _rederiving(ctx.org, [hit]):
            return Placed("deferred", hit.key, rederiving=True)
        for _attempt in range(2):
            read = await _reread(ctx, hit, removals)
            if read is None:
                return Placed("deferred", hit.key, _MOVED)
            here = decision_lineage.stored_at(read.edges, (ctx.doc_namespace, ctx.source_uri))
            restored = decision_lineage.restore_marked_by(read.row, read.edges)
            if restored and _restore_unkept(read, here):
                return Placed("deferred", read.key, _RESTORING)
            if here is not None and decision_lineage.left_as_stored(
                here, read.row, restored=restored
            ):
                return Placed("deferred", read.key)
            target = await _prepared(read, ordered=kind == "changes")
            if target is None:
                continue  # one of its edges or its record moved since the read: read it again
            if kind == "same":
                landed = await _add_edge(
                    ctx, target, quotes, said, "restates", target.record_id, target.record
                )
                return _with_edge("restated", target.key, landed=landed)
            where = decision_versions.place(
                target.stamp, VersionStamp("", said, utc_now()), frozen=target.frozen
            )
            payload = version_payload(inp, people, target.record, said_at=said)
            if where == "proposal":
                written = await _propose(ctx, target, payload, said, quotes, inp.source_class)
            else:
                written = await _write_version(
                    target, inp, people, said, names, history=where == "history"
                )
            if written is None:
                continue  # a version or a proposal moved since the read: read it again
            landed = await _add_edge(ctx, target, quotes, said, "changes", written, payload)
            await _audited(ctx, target, where, written, edge_landed=landed)
            return _with_edge(where, target.key, landed=landed)
    return Placed("deferred", hit.key, _MOVED)


async def _rederiving(org: str, found: Sequence[_Found]) -> str:
    """The key of the first decision of `found` whose remaining sources are stating a
    version again after a privacy removal (a pending `decision_rederivations` row); ''
    for none."""
    keys = {decision_lineage.memory_key_of(f.row): f.key for f in found}
    pending = await decision_rederivations.pending_of(org, keys)
    return next((key for mk, key in keys.items() if mk in pending), "")


def _with_edge(kind: PlacedKind, key: str, *, landed: bool) -> Placed:
    """The placement `kind` onto `key` when this document's edge on it landed; else
    deferred for a mining of the same revision."""
    return Placed(kind, key) if landed else Placed("deferred", key, _EDGE_MOVED)


async def _search(ctx: PlaceContext, own: str, hits: CandidateHits) -> list[_Found]:
    """The extractor's decisions of the candidate's scope that may be it (`_found_in`):
    the row under the candidate's key `own`, then the closest by meaning among the
    extractor's `hits`, each at its own row's similarity. A key this document holds an
    edge on is left out, and so is a row that lacks one of the source's removals."""
    similarity = {own: 1.0}
    for h in await hits.extractors(ctx.cited):
        similarity.setdefault(h.memory_key, h.similarity)
    return await _found_in(
        ctx.org,
        ctx.scope.store,
        {k: s for k, s in similarity.items() if k not in ctx.cited},
        scope=ctx.scope.value,
        first=own,
        eligible=lambda row: carries(row, ctx.removals),
    )


async def _classify(
    ctx: PlaceContext,
    classify: Classify,
    inp: DecisionRecordInput,
    quotes: Sequence[Quote],
    found: Sequence[_Found],
    *,
    owed: Mapping[str, frozenset[str]] | None = None,
) -> tuple[Literal["same", "changes"], _Found] | str | None:
    """The one model call over the found decisions: the most similar one the reply names
    `same` or `changes` with every quote found in the source window, and whose row carries
    each of the removals `owed` names for it (by its `call_id`; none when unnamed), with its
    verdict; None when there is none (the candidate is new). A call that was lost or a
    reply that could not be read leaves the candidate for the next mining, which this
    answers with the deferral's `Placed.retry`: '' for a lost call, which `classify`
    reports, else why the reply could not be read, so a mining of the same revision
    places it."""
    from server.llm.json_text import strip_code_fence

    # The candidate as a stored decision reads, beside the found decisions' statements.
    user = dx.lineage_prompt(
        dx.stored_statement(_texts(inp)),
        [q.text for q in quotes],
        [(f.call_id, f.statement) for f in found],
    )
    reply = await classify(dx.LINEAGE_SYSTEM, user, ctx.section)
    if reply is None:
        return ""
    verdicts = dx.parse_lineage(strip_code_fence(reply), [f.call_id for f in found])
    if verdicts is None:
        return _UNREADABLE
    by_id = {v.key: v for v in verdicts}
    owed = owed or {}
    for f in found:
        v = by_id.get(f.call_id)
        if v is None or v.kind == "different" or not carries(f.row, owed.get(f.call_id, ())):
            continue
        if all(dx.find_span(q, ctx.texts) for q in v.quotes):
            return v.kind, f
    return None


async def _reread(ctx: PlaceContext, hit: _Found, removals: Collection[str]) -> _Target | None:
    """The found decision read again under its lease: its row (the one the search found),
    its active record (the one the model judged, when it judged one), its edges and who
    wrote its current text; None when it is gone, moved to another row or record, no
    longer the extractor's, marked wrong by a person or short of one of the `removals` it
    must carry since the search."""
    ns = ctx.scope.store
    ident = decision_current.extractor_identity(ctx.org, ns)
    with decision_reads(), own_write_reads():
        writer = await live_writer_record(ctx.org, ns, hit.key)
        if writer is None or (writer.agent, writer.user_id, writer.session_id) != EXTRACTOR_WRITER:
            return None
        row = await get_by_key(ident, hit.key, scope=WHOLE_NAMESPACE, fresh=True, strong=True)
        if (
            row is None
            or str(row.memory_id) != hit.memory_id
            or row.status == "rejected"
            or not carries(row, removals)
        ):
            return None
        rec = next(
            (
                r
                for r in await active_decision_records(ctx.org, ns, [hit.key])
                if r.identity == EXTRACTOR_WRITER
            ),
            None,
        )
        if rec is None or hit.record_id not in ("", str(rec.record_id)):
            return None
        authors = await decision_sources.content_authors(
            ctx.org, ns, [(hit.key, row_content_sha256(row))]
        )
    edges = await decision_current.key_edges(
        ctx.org, decision_lineage.memory_key_of(row), row.memory_id
    )
    edges = [e for e in edges if e.state != "deleted"]
    record = svc.parse_record_json(rec.record_json)
    frozen = decision_lineage.decision_frozen_reason(
        row, record, restore_edge(edges), content_author=authors.get(hit.key)
    )
    return _Target(
        row=row,
        writer=writer,
        record=record,
        record_id=str(rec.record_id),
        stamp=decision_versions.stamp_of(rec),
        edges=edges,
        frozen=frozen != "",
    )


async def _prepared(target: _Target, *, ordered: bool) -> _Target | None:
    """The target ready for this document's edge or a new version beside it. Each of its
    edges that names no version is pinned to the current version, which it supports: a
    document that stated the decision then reads as one of several sources, and keeps
    supporting what it stated. For a change (`ordered`), a current version that stores no
    said time (mined before versions were kept) takes the one its author edge holds
    (`decision_current.stamp_said`), so the change is placed on the clock every reader
    orders the versions by. None when an edge or the record moved since the read."""
    org = target.row.org
    todo = [e for e in target.edges if not e.record_ids]
    if todo and await decision_sources.pin_edges(org, todo, target.record_id) != len(todo):
        return None
    if not ordered or target.stamp.said_at is not None:
        return target
    authored = decision_versions.authored_at(target.edges, target.record_id)
    if authored is None:
        return target
    said = await decision_current.stamp_said(
        org, target.row.namespace, target.key, target.record_id, authored, row=target.row
    )
    if said is None:
        return None
    return replace(target, stamp=replace(target.stamp, said_at=said))


async def _write_version(
    target: _Target,
    inp: DecisionRecordInput,
    people: People | None,
    said: datetime,
    names: Sequence[str],
    *,
    history: bool,
) -> str | None:
    """The version written over the target as read, the row of a current one naming the
    candidate's entity `names`; None when a writer outside the lease moved the decision
    since (the caller reads it again once)."""
    from server.memory.app.decision import write_version

    try:
        return await write_version(
            target.row, target.writer, inp, people, said_at=said, history=history, names=names
        )
    except HTTPException as e:
        if e.status_code != 409:
            raise
    except (PreconditionFailedError, NotFoundError):
        pass
    return None


async def _audited(
    ctx: PlaceContext, target: _Target, where: str, record_id: str, *, edge_landed: bool
) -> None:
    """The audit row of a version or a proposal this document placed onto the target, and
    whether this document's edge on it landed. The document is named by its address's
    hash, as `decision.cascade` names one: an audit row outlives the document's erasure.
    It carries the label of the target's row as `_reread` read it, which holds every
    removal entry of the document's label (`decision_current.audit_version`), so only a
    reader of the decision is served it, in a run outside a request or worker pass too
    (`loom decisions extract`), where no read or write notes the row."""
    subject = {
        "memory_key": target.key,
        "action": where,
        "record_id": record_id,
        "base_record_id": target.record_id,
        "doc_namespace": ctx.doc_namespace,
        "address_sha256": address_sha256(ctx.source_uri),
        "edge_landed": edge_landed,
    }
    await decision_current.audit_version(ctx.org, target.row.namespace, subject, row=target.row)


async def _propose(
    ctx: PlaceContext,
    target: _Target,
    payload: dict[str, Any],
    said: datetime,
    quotes: tuple[Quote, ...],
    source_class: DeclaredSourceClass | None,
) -> str | None:
    """Store the change, the record `payload`, as a proposal over the target's current
    version: pending when it was said after every pending proposal of the key (ingest
    time breaking a tie), which turn `superseded` first, so the key never holds two; else
    `superseded` at once. Answers its id; None, with nothing stored, when a pending
    proposal moved since its read (the caller reads the target again). A record the
    blacklist refuses raises before anything is written, as its current version would,
    and so does one that holds a value a field refuses (`svc.check_values`): the proposal
    stores a record a version can be written from, in a text written as a record's is
    (`stored_record_json`). It stores the class its statement declares (`source_class`,
    '' for none), so an accept stores its version as `write_version` stores one the
    statement writes."""
    from server.memory.app.decision import check_version_blacklist
    from server.memory.app.records import stored_record_json

    org = ctx.org
    await check_version_blacklist(org, target.row.namespace, payload)
    svc.check_values(payload)
    pending = await _pending(org, target.memory_key)
    now = utc_now()
    later = [
        p for p in pending if (as_aware_utc(p.said_at), as_aware_utc(p.created_at)) > (said, now)
    ]
    if not later and not await _superseded(org, pending):
        return None
    proposal = Proposal(
        key=decision_proposals.stored_key(target.memory_key),
        proposal_id=str(uuid.uuid4()),
        base_record_id=target.record_id,
        record_json=stored_record_json(payload),
        source_class=source_class or "",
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
    return proposal.proposal_id


async def _pending(org: str, key: MemoryKey) -> list[Proposal]:
    """The pending proposals of the decision `key`, which a new proposal supersedes or
    joins as superseded, and the decision's delete supersedes: under the key's namespace
    for a row of its derived shadow too (`decision_proposals.stored_key`)."""
    key = decision_proposals.stored_key(key)
    namespace, memory_key = key[0], key[4]
    with decision_reads(), own_write_reads():
        pending = await decision_proposals.pending_of(org, namespace, [memory_key])
    return [p for p in pending.get(memory_key, []) if p.key == key]


async def _superseded(org: str, pending: Sequence[Proposal]) -> bool:
    """Turn each of `pending` `superseded` over its read version; whether every one landed."""
    landed = [await decision_proposals.set_state(org, p, "superseded") for p in pending]
    return all(landed)


async def supersede_pending(org: str, key: MemoryKey) -> None:
    """Turn every pending proposal of the decision `key`, which the caller deleted under
    its review lease, `superseded`: none waits on a decision that is gone. A proposal
    that moved since its read is read again once; one still pending then raises."""
    for _attempt in range(2):
        if await _superseded(org, await _pending(org, key)):
            return
    raise PreconditionFailedError(
        f"a proposal of decision {key[4]!r} changed while it was superseded; mine it again"
    )


async def _add_edge(
    ctx: PlaceContext,
    target: _Target,
    quotes: tuple[Quote, ...],
    said: datetime,
    stance: str,
    record_id: str,
    fields: Mapping[str, Any],
) -> bool:
    """This document's edge on the target, supporting `record_id` (whose record is
    `fields`, which its check flags are found in), then the key's lineage folded to
    `memory_decision_lineage_max_sources` unfolded edges. A current version marked
    `source_gone` that the edge supports loses the mark: it has a live source again, and
    one that moved since its read keeps it until the decision's next removal plan. False,
    with nothing folded or unmarked, when the edge did not land: this document's stored
    edge moved since its read (an erasure stamp, or another writer's rewrite), so the
    write missed it or left it as it is."""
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
        check_flags=await ctx.check_flags(fields, tagged) if ctx.check_flags else (),
        widened=ctx.widened,
    )
    edge = replace(
        fresh,
        doc_user_id=ctx.doc_user_id,
        said_at=said,
        speaker=tagged[0].speaker if tagged else "",
        speaker_keys=speaker_person_keys(tagged, ctx.turn_map),
        record_ids=(record_id,),
        scope=ctx.scope.value,
        stance=stance,
    )
    # A stored edge of this document (it is a source of the decision and now states it
    # otherwise) is rewritten to support what it states now, its stance with it.
    if await decision_lineage.record_mined(ctx.org, [(target.row, edge)], form="placed"):
        return False
    edges = await decision_current.key_edges(ctx.org, target.memory_key, target.row.memory_id)
    # The write answers only rewrites that missed: read back that the edge at this address
    # is a live one naming the version, not a stored edge the write declined to replace.
    here = decision_lineage.stored_at(edges, edge.address)
    if not (
        here
        and here.state == "live"
        and decision_lineage.replaceable(here)
        and record_id in here.record_ids
    ):
        return False
    if record_id == target.record_id and target.record.get("source_gone"):
        await decision_current.unmark_source_gone(ctx.org, target.row.namespace, target.key, [here])
    cap = settings.memory_decision_lineage_max_sources
    _kept, folding = decision_versions.fold([e for e in edges if e.state in SUPPORTING_STATES], cap)
    if folding:
        await decision_sources.fold_edges(ctx.org, folding)
    return True


__all__ = [
    "COMPARE_ASKS",
    "CandidateHits",
    "CandidateReads",
    "LabelWait",
    "PlaceContext",
    "Placed",
    "ScopeCompared",
    "ScopeMatch",
    "ask_compare",
    "compares_scopes",
    "carries",
    "decision_label",
    "label_removals",
    "link_scopes",
    "place_candidate",
    "place_change",
    "scope_match",
    "supersede_pending",
]
