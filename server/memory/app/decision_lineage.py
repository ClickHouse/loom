"""The lineage of mined decisions as the memory plane serves it: the edge the extractor
writes for each decision it records, the frozen rule over a row and its edge, the
document a citation names, and what a removal of documents would do to their decisions
(docs/architecture/decision-lineage.md). Other planes read lineage through here, never
through the store."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final, Literal

from fastapi import HTTPException

from server.auth.authz import row_in_scope
from server.auth.context import current_auth
from server.core import label_scope, naming, request_work
from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import OverloadedError, ValidationError
from server.knowledge.app import document_state
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.removals import PRIVACY_CAUSES, TERMS_CAUSES
from server.memory.api.models_crud import MemoryRestoreInput, MemoryRestoreOutput
from server.memory.app import decision_causes
from server.memory.app.decisions import has_outcome
from server.memory.domain.decision_schema import OUTCOME_KNOWN_TAG
from server.memory.domain.lineage import (
    CASCADE_ACTOR,
    DOCUMENT_RESTORE,
    ERASURE_CAUSE,
    EXTRACTOR_AGENT,
    FLAGS_MAX,
    MARKABLE_STATES,
    MEMORY_RESTORE_WINDOW,
    QUOTES_MAX,
    RESTORED,
    CheckFlag,
    LineageEdge,
    MemoryKey,
    Quote,
    cut_quote,
    frozen_reason,
    is_pr_address,
    is_served,
    item_time_of,
    item_type_of,
    origin_of,
    own_edges,
    parse_citation,
    pick_cited,
    privacy_marked,
    quote_sha256,
    restore_edge,
    restore_marked,
    source_name_of,
)
from server.memory.domain.trust import attests, row_content_sha256
from server.memory.store import MemoryRow, memory_rows_by_identity_keys, pg_memory, records
from server.memory.store import decision_sources as store
from server.observability import audit, degradations
from server.operations.base import Role

log = logging.getLogger(__name__)

# not a setting: a removal preview names at most this many documents (one dialog's page)
REMOVAL_EFFECTS_MAX = 1000
RESTORE_DECISIONS_MAX: Final = 200  # not a setting: a request's bound
RESTORE_CONCURRENCY: Final = 8  # not a setting: memory.restore calls at once
RESTORABLE_IDS_MAX: Final = 50  # not a setting: the ids one deleted document's row names
# Set for memory.restore calls a document's restore makes (`restore_row`), which leave the
# stamp on the row's edges for the live write after them (`clear_person_restore`).
_DOCUMENT_RESTORE_CALL: ContextVar[bool] = ContextVar("decision_document_restore", default=False)
# Why a document's restore defers a decision whose review lease is held: by a review, a move
# or the cascade. The cascade's next pass revives it once every own document is live, within
# the restore window (R3).
_LEASE_BUSY: Final = (
    "decision busy; the cascade's next pass restores it once all its documents are back"
)
# The edge states a removal acts on: the others are not served.
_SERVED_EDGES = ("live", "kept")

DocRef = tuple[str, str]  # (doc_namespace, source_uri)


def memory_key_of(row: MemoryRow) -> MemoryKey:
    """The row's decision key: its identity without the org, as an edge names it."""
    return (row.namespace, row.agent, row.user_id, row.session_id, row.memory_key)


def served(row: MemoryRow) -> bool:
    """Not tombstoned, and in a status the cascade judges (`lineage.is_served`)."""
    return is_served(row.tombstoned_at, row.status)


def fresh_edge(
    org: str,
    row: MemoryRow,
    *,
    doc_namespace: str,
    source_uri: str,
    section: str,
    doc_revision: int,
    doc_metadata: Mapping[str, Any],
    quotes: Sequence[Quote],
    check_flags: Sequence[CheckFlag],
    widened: bool = False,
) -> LineageEdge:
    """The `live` edge of an extractor row just written from a document: origin
    (`origin_of`, `widened` once every live server serves the email and issue origins),
    item type and time from `doc_metadata`, the source name from its `_tags` and the
    uploader from its `_user_id` ('' when absent), `judged_version` the row's version, at
    most QUOTES_MAX quotes and FLAGS_MAX flags, each quote cut, and the outcome hash taken
    from the first quote as cut. The caller passes it to `record_mined`."""
    cut = tuple(replace(q, text=cut_quote(q.text)) for q in quotes[:QUOTES_MAX])
    return LineageEdge(
        org=org,
        key=memory_key_of(row),
        doc_namespace=doc_namespace,
        source_uri=source_uri,
        memory_id=row.memory_id,
        section=section,
        doc_revision=doc_revision,
        origin=origin_of(doc_metadata, widened=widened),
        item_type=item_type_of(doc_metadata),
        item_time=item_time_of(doc_metadata),
        quotes=cut,
        outcome_quote_sha256=quote_sha256(cut[0].text) if cut else "",
        check_flags=tuple(check_flags[:FLAGS_MAX]),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        source_name=source_name_of(list(doc_metadata.get("_tags") or ())),
        judged_version=row.version,
        doc_user_id=str(doc_metadata.get("_user_id") or ""),
    )


def differs(stored: LineageEdge, fresh: LineageEdge, *, placed: bool = False) -> bool:
    """A live edge of the row says other than what the extractor just mined; its check
    flags too, so a re-mine gives an edge written before flags were found its flags. With
    `placed` (a placement's edge), the versions it supports and its stance too."""
    said = (
        stored.section,
        stored.doc_revision,
        stored.quotes,
        stored.source_name,
        stored.check_flags,
    ) != (fresh.section, fresh.doc_revision, fresh.quotes, fresh.source_name, fresh.check_flags)
    return said or (
        placed and (stored.record_ids, stored.stance) != (fresh.record_ids, fresh.stance)
    )


def edge_wanted(
    stored: LineageEdge | None,
    row: MemoryRow,
    fresh: LineageEdge,
    *,
    restored: bool,
    placed: bool = False,
) -> bool:
    """Whether the row's edge at this address is to be written as `fresh`: none is stored
    (None), or the stored one may be replaced and names another row (an earlier
    incarnation's), is retired while the row is served, or is live and says other than what
    was just mined (`differs`, with `placed` for a placement's edge). A refused or
    erasure-marked edge stays, and so does the row's own kept edge, and its retired edge
    while the row is not served or its own edges mark a person's restore (`restored`;
    `left_as_stored`)."""
    if stored is None:
        return True
    if left_as_stored(stored, row, restored=restored):
        return False
    if stored.memory_id != row.memory_id or stored.state == "retired":
        return True
    return stored.state == "live" and differs(stored, fresh, placed=placed)


def left_as_stored(stored: LineageEdge, row: MemoryRow, *, restored: bool) -> bool:
    """Whether a fresh edge of `row` leaves the stored edge at its address as it is: a
    refused or erasure-marked edge (`replaceable`), the row's own kept edge, and its retired
    edge while the row is not served, or while the row's own edges mark a person's restore
    (`restored`, from `restore_marked_by`): `memory.restore` writes no edge, so turned live
    here, the edge would take the restore with it, and the cascade's next pass turns it live
    once it has written the restore on the edges at gone documents (R8), or once every
    document is back (R11)."""
    if not replaceable(stored):
        return True
    if stored.memory_id != row.memory_id:
        return False
    return stored.state == "kept" or (stored.state == "retired" and (restored or not served(row)))


def restore_marked_by(row: MemoryRow, edges: Sequence[LineageEdge]) -> bool:
    """Whether `row`'s own edges among the key's `edges` (any state), less the deleted
    ones, mark a person's restore of it (`lineage.restore_marked`)."""
    return restore_marked(
        [e for e in edges if e.memory_id == str(row.memory_id) and e.state != "deleted"]
    )


def stored_at(edges: Sequence[LineageEdge], ref: DocRef) -> LineageEdge | None:
    """The stored edge at a document's address; a deleted edge names no address."""
    return next((e for e in edges if e.address == ref and e.state != "deleted"), None)


def replaceable(stored: LineageEdge) -> bool:
    """Whether a fresh edge may replace the stored one at its address: neither a refused
    edge nor an erasure-marked one, which keeps its stamp."""
    return stored.state != "refused" and stored.cause != ERASURE_CAUSE


async def record_mined(
    org: str,
    mined: Sequence[tuple[MemoryRow, LineageEdge]],
    *,
    form: store.RewriteForm = "plain",
) -> list[LineageEdge]:
    """Write the `live` edge of each row the extractor just wrote from a document, paired
    with its `fresh_edge`: one read of the rows' edges, one insert of the edges where none
    is stored at the address, and one rewrite, read back, per slice of the stored edges
    `edge_wanted` replaces, each over the version read and the row's own edges read with it
    (`restore_marked_by`). The `lineage` form (the fresh edges carry their said time and
    speaker, once every live server keeps one record per mined decision) rewrites a stored
    edge's lineage columns too, which it keeps otherwise. The `placed` form (a placement's
    edges, which name the version they support) rewrites those and a stored edge's versions
    and stance, so a document that now states a decision otherwise supports its change
    alone; another form rewrites them only on an earlier incarnation's edge, which supports
    none of the row's versions. An edge at another address is never touched. Answers the
    fresh edges whose rewrite did not land: the stored edge moved since the read (an erasure
    stamp, which stays, or another writer's rewrite); a stored edge `edge_wanted` keeps is
    neither written nor answered. Raises what a read or a write raises."""
    if not mined:
        return []
    stored = await store.edges_of_decisions(org, [fresh.key for _row, fresh in mined])
    new: list[LineageEdge] = []
    rewrites: list[tuple[LineageEdge, int]] = []
    for row, fresh in mined:
        edges = stored.get(fresh.key, [])
        at = stored_at(edges, fresh.address)
        if at is None:
            new.append(fresh)
        elif edge_wanted(
            at, row, fresh, restored=restore_marked_by(row, edges), placed=form == "placed"
        ):
            rewrites.append((fresh, at.version))
    await store.write_edges(new)
    return await store.rewrite_edges(rewrites, form=form)


def frozen_by(
    row: MemoryRow,
    edge: LineageEdge | None,
    *,
    content_author: str | None,
    outcome_tag: bool = True,
) -> str:
    """Why the row stays when its document leaves (`lineage.frozen_reason`), or ''. An
    edge naming another row is an earlier incarnation's and reads as none. With
    `outcome_tag` False the row's outcome tag is not read, so the later reasons are: for
    a caller that reads the outcome from the decision's record. `content_author` None:
    the author was not found, so every reason but "edited" is judged."""
    kept_by = edge.kept_by if edge is not None and edge.memory_id == row.memory_id else ""
    tags = row.tags if outcome_tag else [t for t in row.tags if t != OUTCOME_KNOWN_TAG]
    return frozen_reason(
        pinned=row.pinned,
        verified_by=row.verified_by,
        verified_sha256=row.verified_sha256,
        current_sha256=row_content_sha256(row),
        tags=tags,
        content_author=content_author,
        edge_kept_by=kept_by,
    )


def restore_recorded(row: MemoryRow, edge: LineageEdge | None) -> bool:
    """Whether the row's own `kept` edge `edge` records a person's restore, whatever
    reason `frozen_by` gives first: the one reason the row itself cannot show, which a
    purge that keeps the row writes to the key's `deleted` edges as its mark
    (`decision_purge.purge_decisions`' `kept_there`)."""
    return edge is not None and edge.memory_id == row.memory_id and edge.kept_by == RESTORED


async def content_authors_of(org: str, namespace: str, rows: Sequence[MemoryRow]) -> dict[str, str]:
    """memory_key → the actor of the first version holding the content of `rows` (one per
    key) of the namespace `namespace`: under its name, whose versions came before any move,
    then, for a row stored under the key's other name whose content no version here holds,
    under that name. A key missing from the answer has an unknown author."""
    authors = await store.content_authors(
        org, namespace, [(r.memory_key, row_content_sha256(r)) for r in rows]
    )
    apart = [r for r in rows if r.namespace != namespace and r.memory_key not in authors]
    if apart:
        authors |= await store.content_authors(
            org, apart[0].namespace, [(r.memory_key, row_content_sha256(r)) for r in apart]
        )
    return authors


def decision_frozen_reason(
    row: MemoryRow,
    record: dict[str, Any],
    edge: LineageEdge | None,
    *,
    content_author: str | None,
) -> str:
    """Why a person or a process stands behind the extractor's decision `row` at its
    current version, or '': pinned or attested first; `outcome` when its record `record`
    holds one, read from the record rather than the row's tag, since recording the outcome
    rewrote the row's text and the lineage rule would read its writer as an edit;
    `unknown` when the author of its current content was not read, which leaves the
    decision as it is; else the lineage frozen rule over the row and `edge` (edited,
    restored)."""
    if row.pinned:
        return "pinned"
    if attests(row.verified_by, row.verified_sha256, row_content_sha256(row)):
        return "attested"
    if has_outcome(record):
        return "outcome"
    if content_author is None:
        return "unknown"
    return frozen_by(row, edge, content_author=content_author, outcome_tag=False)


async def cited_heads(
    org: str, rows: Sequence[MemoryRow]
) -> tuple[dict[str, DocRef | None], dict[DocRef, HeadFacts]]:
    """key → the document each row's citation names (None: unparsable), and the head of
    each named document that has one: one head read per cited namespace over every
    candidate a citation may name, so a heading holding a `#` resolves as it is stored."""
    parsed = {row.memory_key: parse_citation(row.source_resource_id) for row in rows}
    wanted: dict[str, set[str]] = defaultdict(set)
    for got in parsed.values():
        if got is not None:
            wanted[got[0]].update(got[1])
    found = {ns: await document_state.head_facts(org, ns, uris) for ns, uris in wanted.items()}
    cited: dict[str, DocRef | None] = {}
    heads: dict[DocRef, HeadFacts] = {}
    for key, got in parsed.items():
        if got is None:
            cited[key] = None
            continue
        ns, candidates = got
        ref = cited[key] = (ns, pick_cited(candidates, found[ns]))
        if ref[1] in found[ns]:
            heads[ref] = found[ns][ref[1]]
    return cited, heads


async def removal_effects(
    org: str, doc_namespace: str, uris: Sequence[str]
) -> dict[str, tuple[int, int]]:
    """uri → (unfrozen, frozen): the decisions mined from it whose row the caller is served
    that its removal would retire or delete, and those it would keep as "source gone". A
    key with another live document, an unknown author, an earlier incarnation's edge here,
    a namespace the caller may not read, or a row the caller's label scope leaves out
    (`_admitted_heads`) counts in neither. With a caller, the request's store figures are
    held back before the first read (`_hold_figures`)."""
    if len(uris) > REMOVAL_EFFECTS_MAX:
        raise ValueError(f"at most {REMOVAL_EFFECTS_MAX} documents per removal preview")
    counts = dict.fromkeys(uris, (0, 0))
    called = set(uris)
    if called:
        _hold_figures()
    mined: dict[MemoryKey, list[LineageEdge]] = defaultdict(list)
    for e in await store.edges_of_documents(org, doc_namespace, list(called)):
        if e.state in _SERVED_EDGES:
            mined[e.key].append(e)
    readable = await _readable(org, {k[0] for k in mined})
    heads = await _admitted_heads(
        org, [k for k in mined if k[0] in readable], include_tombstoned=False
    )
    frozen = await _frozen_alone(org, doc_namespace, called, mined, heads)
    for k, is_frozen in frozen.items():
        for uri in {e.source_uri for e in mined[k]}:
            unfrozen, kept = counts[uri]
            counts[uri] = (unfrozen, kept + 1) if is_frozen else (unfrozen + 1, kept)
    return counts


async def _heads(
    org: str, keys: Collection[MemoryKey], *, include_tombstoned: bool
) -> dict[MemoryKey, MemoryRow]:
    """The extractor's head of each key that has one."""
    found = await memory_rows_by_identity_keys(
        [(org, *k) for k in keys], sequential=True, include_tombstoned=include_tombstoned
    )
    return {k6[1:]: row for k6, row in found.items()}


async def _admitted_heads(
    org: str, keys: Collection[MemoryKey], *, include_tombstoned: bool
) -> dict[MemoryKey, MemoryRow]:
    """`_heads` less those the request's label scope of each key's target leaves out
    (`label_scope.admits` on `loom.memory`'s rules), so a decision whose row the caller is
    not served answers as a key with no row, and no later read or write asks for it. A
    count reports on the namespace's rows, so the scope lets in no version a publication
    request names (`without_requested`). The scope of every target of `keys` is read
    before the heads, whatever the read finds; memory.restore reads its key under the
    same scope. The heads read reads a row before it is judged, so each scope and the org
    decide, before it, whether the request holds its store figures back
    (`request_work.withhold_store_parts_under`)."""
    scopes = {
        ns: label_scope.without_requested(await label_scope.scope(org, [ns]))
        for ns in sorted({naming.target_of(k[0]) for k in keys})
    }
    for scope in scopes.values():
        await request_work.withhold_store_parts_under(org, scope)
    found = await _heads(org, keys, include_tombstoned=include_tombstoned)
    return {
        k: row
        for k, row in found.items()
        if label_scope.admits(row, scopes[naming.target_of(k[0])], table="loom.memory")
    }


def _hold_figures() -> None:
    """With a caller, hold the request's store figures back before the first read of the
    edges at a document's address: they are of decisions in any namespace and of any
    label, so the statements, rows and bytes would tell one it is not served from none.
    With no caller (a worker, auth off) no row is hidden."""
    if current_auth() is not None:
        request_work.withhold_store_parts()


async def _frozen_alone(
    org: str,
    doc_namespace: str,
    called: set[str],
    mined: Mapping[MemoryKey, Sequence[LineageEdge]],
    heads: Mapping[MemoryKey, MemoryRow],
) -> dict[MemoryKey, bool]:
    """key → whether its row is frozen, for each key of `mined` (its edges to the `called`
    documents) that a removal of those documents decides: a served head whose edges there
    are all its own and that no live document outside the call holds. A restore is read
    from any of the row's own edges, at a document in the call or not (`restore_edge`).
    A key whose author was not read is absent."""
    standing = {k: row for k, row in heads.items() if k in mined and served(row)}
    every = await store.edges_of_decisions(org, list(standing)) if standing else {}
    elsewhere = await _live_elsewhere(org, doc_namespace, called, standing, every)
    by_ns: dict[str, list[MemoryRow]] = defaultdict(list)
    for k, row in standing.items():
        if k not in elsewhere and all(e.memory_id == row.memory_id for e in mined[k]):
            by_ns[k[0]].append(row)
    out: dict[MemoryKey, bool] = {}
    for ns, rows in sorted(by_ns.items()):
        authors = await store.content_authors(
            org, ns, [(r.memory_key, row_content_sha256(r)) for r in rows]
        )
        for row in rows:
            author = authors.get(row.memory_key)
            if author is None:
                continue
            k = memory_key_of(row)
            own = own_edges(row.memory_id, every.get(k, []))
            out[k] = frozen_by(row, restore_edge(own), content_author=author) != ""
    return out


def _in_call(edge: LineageEdge, doc_namespace: str, called: set[str]) -> bool:
    return edge.doc_namespace == doc_namespace and edge.source_uri in called


async def _live_elsewhere(
    org: str,
    doc_namespace: str,
    called: set[str],
    heads: Mapping[MemoryKey, MemoryRow],
    every: Mapping[MemoryKey, Sequence[LineageEdge]],
) -> set[MemoryKey]:
    """The keys of `heads` whose row also cites a live document outside the call, or a
    merged PR's description (`decision_causes.is_pr_description`), read from `every`, each
    key's edges. The documents are read under the caller's label condition
    (`document_state.admitted_head_facts`): a document the caller's labels hide reads as
    an address with no row, so a count never tells whether it is live. A withheld copy
    counts as stored, as the cascade keeps it."""
    if not heads:
        return set()
    other: dict[MemoryKey, list[DocRef]] = {}
    for k, edges in every.items():
        refs = [
            e.address
            for e in own_edges(heads[k].memory_id, edges)
            if e.state != "deleted" and not _in_call(e, doc_namespace, called)
        ]
        if refs:
            other[k] = refs
    cited = {ref for refs in other.values() for ref in refs}
    by_ns: dict[str, set[str]] = defaultdict(set)
    for ns, uri in cited:
        by_ns[ns].add(uri)
    facts: dict[DocRef, HeadFacts] = {}
    for ns, uris in sorted(by_ns.items()):
        found = await document_state.admitted_head_facts(org, ns, uris)
        facts.update(((ns, uri), f) for uri, f in found.items())
    # Records only where a PR's description can be: an address of its shape with no row.
    records = await decision_causes.removal_records(
        org, [ref for ref in cited if is_pr_address(ref[1]) and ref not in facts]
    )
    live = {
        ref
        for ref in cited
        if not decision_causes.is_gone(facts, ref)
        or decision_causes.is_pr_description(facts, records, ref)
    }
    return {k for k, refs in other.items() if any(ref in live for ref in refs)}


@dataclass(frozen=True, slots=True)
class CascadeTally:
    """Decisions the cascade retired, deleted or kept after their document was removed."""

    retired: int = 0
    deleted: int = 0
    kept: int = 0


@dataclass(frozen=True, slots=True)
class SourceTally:
    """Decisions with a live edge to a source's documents, by what a removal would do."""

    unfrozen: int = 0
    frozen: int = 0


@dataclass(frozen=True, slots=True)
class RestorableCounts:
    """What a restore of one deleted document brings back: the decisions the cascade
    retired for it (any age), those a restore now restores (`ids`, at most
    RESTORABLE_IDS_MAX), and when the first of those stops being restorable."""

    retired: int = 0
    restorable: int = 0
    until: datetime | None = None
    ids: tuple[str, ...] = ()


def _tally(counts: Mapping[str, int]) -> CascadeTally:
    return CascadeTally(
        retired=counts.get("retired", 0),
        deleted=counts.get("deleted", 0),
        kept=counts.get("kept", 0),
    )


async def _counted_scope(org: str, namespace: str) -> label_scope.LabelScope:
    """The request's label scope of `namespace`, which a count of its decisions judges
    each decision's row by, with no requested version: a count reports on the namespace's
    rows (`label_scope.without_requested`). The count reads a row before the condition
    leaves it out, so the scope and the org decide here, before it, whether the request
    holds its store figures back (`request_work.withhold_store_parts_under`)."""
    scope = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    await request_work.withhold_store_parts_under(org, scope)
    return scope


async def cascade_counts(org: str, namespace: str) -> CascadeTally:
    """Extractor decisions of `namespace` retired, deleted or kept, from their edges (one
    per edge), counting only the edges of a decision whose row the caller is served
    (`store.cascade_counts`)."""
    scope = await _counted_scope(org, namespace)
    return _tally(await store.cascade_counts(org, namespace, scope=scope))


async def cascade_by_source(org: str, namespace: str, source_name: str) -> CascadeTally:
    """The same, for edges to that source's documents in `namespace`."""
    scope = await _counted_scope(org, namespace)
    return _tally(await store.cascade_counts(org, namespace, scope=scope, source_name=source_name))


async def cascade_by_sources(
    org: str, namespace: str, names: Sequence[str]
) -> dict[str, CascadeTally]:
    """`cascade_by_source` for several sources at once; a name with no edge answers
    CascadeTally()."""
    scope = await _counted_scope(org, namespace)
    found = await store.cascade_by_sources(org, namespace, names, scope=scope)
    return {name: _tally(found.get(name, {})) for name in names}


async def source_decisions(org: str, namespace: str, source_name: str) -> SourceTally:
    """Decisions whose row the caller is served with a live edge to the source's
    documents (approximate: an edit by a person is not read)."""
    scope = await _counted_scope(org, namespace)
    unfrozen, frozen = await store.source_decisions(org, namespace, source_name, scope=scope)
    return SourceTally(unfrozen=unfrozen, frozen=frozen)


async def kept_edges(org: str, namespace: str, limit: int) -> list[LineageEdge]:
    """The namespace's kept edges of decisions whose row the caller is served, newest
    first (`store.kept_edges`)."""
    scope = await _counted_scope(org, namespace)
    return await store.kept_edges(org, namespace, limit, scope=scope)


async def repoint_edges(
    org: str, mapping: Mapping[DocRef, DocRef], *, source_name: str, pass_id: str
) -> int:
    """For each served edge citing a document of `mapping`, an edge of the same decision
    at the document it maps to, a copy of the same item another source keeps: its revision
    that document's, its source `source_name`, and `pass_id` naming the change that moved
    it, so the decision's provenance says why it cites the new copy. A decision already
    citing the new copy keeps its edge there, so a call again writes nothing twice. The
    old edge stays until its document goes, whose removal then keeps the decision as one
    with a live document elsewhere (`_live_elsewhere`). Returns the edges written."""
    by_ns: dict[str, list[str]] = defaultdict(list)
    for doc_ns, uri in mapping:
        by_ns[doc_ns].append(uri)
    cited: list[LineageEdge] = []
    for doc_ns, uris in sorted(by_ns.items()):
        found = await store.edges_of_documents(org, doc_ns, uris)
        cited += [e for e in found if e.state in _SERVED_EDGES]
    if not cited:
        return 0
    held = await store.edges_of_decisions(org, list({e.key for e in cited}))
    targets: dict[str, set[str]] = defaultdict(set)
    for e in cited:
        new_ns, new_uri = mapping[e.address]
        targets[new_ns].add(new_uri)
    heads: dict[DocRef, HeadFacts] = {}
    for doc_ns, wanted in sorted(targets.items()):
        found_heads = await document_state.head_facts(org, doc_ns, wanted)
        heads.update(((doc_ns, uri), f) for uri, f in found_heads.items())
    fresh: dict[tuple[MemoryKey, DocRef], LineageEdge] = {}
    for e in cited:
        ref = mapping[e.address]
        head = heads.get(ref)
        if head is None or head.deleted or stored_at(held.get(e.key, ()), ref) is not None:
            continue
        fresh.setdefault(
            (e.key, ref),
            replace(
                e,
                doc_namespace=ref[0],
                source_uri=ref[1],
                doc_revision=head.revision,
                source_name=source_name,
                pass_id=pass_id,
                doc_user_id=head.user_id,
                changed_at=None,
                version=0,
            ),
        )
    await store.write_edges(list(fresh.values()))
    return len(fresh)


MARK_PAGE: Final = 10_000  # not a setting: the edges one read of a source's edges answers


@dataclass(slots=True)
class Marked:
    """What `mark_source` did: the edges it stamped, the kept edges it turned live, the
    addresses a hold left unstamped and those it left to the cascade (`pending`, both
    sorted), whether it wrote every edge (False when an edge was rewritten since its read,
    the reader of the holds left a page, or `stop` ended the pages early), and the keyset
    position its pages reached: past the last page whose every edge was written, where the
    next call resumes, so it reads no page written whole again."""

    marked: int = 0
    restated: int = 0
    held: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    complete: bool = True
    after: tuple[str, str] = ("", "")


async def mark_source(
    org: str,
    namespace: str,
    source_name: str,
    *,
    cause: str,
    pass_id: str,
    held: Callable[[Sequence[str]], Awaitable[Collection[str] | None]],
    uris: Sequence[str] | None = None,
    after: tuple[str, str] = ("", ""),
    stop: Callable[[], bool] | None = None,
    due: Callable[[LineageEdge], bool] | None = None,
    uri_suffix: str = "",
) -> Marked:
    """Stamp `cause`, a privacy cause, on the markable edges (`MARKABLE_STATES`) of the
    extractor's decisions in `namespace` citing `source_name`'s documents of the namespace
    whose address ends in `uri_suffix` (in a mirror, the source's `#<id>`: there a document
    is its source's by that id, never by its name), that carry no privacy cause yet, that
    are `due` when it is given, and whose address `held` does not cover: every such edge
    past the keyset position `after`, a page of `MARK_PAGE` at a time until a page is
    written short or `stop` answers true between two pages, or with `uris` those of these
    addresses alone. `held` is asked once a page, beside its writes, with the sorted
    distinct addresses of the edges the page would write, and answers the held ones of
    them, or None to leave the page unwritten, none of its addresses answered in `Marked`,
    and end the pages there.
    The stamp is the decision cascade's own phase-1 mark: state, `kept_by`, `changed_at`
    and the judged version stay, and the cascade then decides each decision by its rules.
    With `due`, which needs a provider's terms (`TERMS_CAUSES`) as `cause`, a `kept` edge
    under the same answer of `held` is written `live` too, with its own cause when that is
    a terms cause, else once `due` with `cause`, so the cascade purges its decision; a due
    edge that still carries another privacy cause's mark is left to the cascade, and its
    address answered in `Marked.pending` (docs/architecture/decision-lineage.md#terms-causes).
    ValueError for a cause that is no privacy cause, or `due` with another."""
    if cause not in PRIVACY_CAUSES:
        raise ValueError(f"not a privacy cause: {cause!r}")
    if due is not None and cause not in TERMS_CAUSES:
        raise ValueError(f"a due stamp needs a provider's terms: {cause!r}")
    out = Marked()
    kept: set[str] = set()
    pending: set[str] = set()

    def stamped(e: LineageEdge) -> bool:
        return (
            e.state in MARKABLE_STATES and e.cause not in PRIVACY_CAUSES and (due is None or due(e))
        )

    def restated(e: LineageEdge) -> bool:
        return due is not None and e.state == "kept" and (e.cause in TERMS_CAUSES or due(e))

    def awaited(e: LineageEdge) -> bool:
        return due is not None and privacy_marked(e) and e.cause not in TERMS_CAUSES and due(e)

    async def stamp(edges: Sequence[LineageEdge]) -> None:
        todo = [e for e in edges if stamped(e) or restated(e)]
        # Asked once, beside the page's writes, and not at all for a page with none.
        covered = await held(sorted({e.source_uri for e in todo})) if todo else ()
        if covered is None:
            # The page is left whole, none of its addresses answered: the next call
            # reads it again.
            out.complete = False
            return
        pending.update(e.source_uri for e in edges if awaited(e))
        groups: dict[tuple[str, str], list[LineageEdge]] = defaultdict(list)
        turned: dict[str, list[LineageEdge]] = defaultdict(list)
        for e in todo:
            if e.source_uri in covered:
                kept.add(e.source_uri)
            elif e.state == "kept":
                turned[e.cause if e.cause in TERMS_CAUSES else cause].append(e)
            else:
                groups[(e.state, e.kept_by)].append(e)
        for (state, kept_by), group in sorted(groups.items()):
            written = await store.set_edge_state(
                group, state=state, cause=cause, kept_by=kept_by, pass_id=pass_id
            )
            out.marked += written
            out.complete = out.complete and written == len(group)
        for kept_cause, group in sorted(turned.items()):
            written = await store.set_edge_state(
                group, state="live", cause=kept_cause, pass_id=pass_id
            )
            out.restated += written
            out.complete = out.complete and written == len(group)

    # Every statement is a decision statement: the reads pick the edges stamped, and each
    # write's read back decides whether the stamping is complete.
    with decision_reads():
        if uris is not None:
            found = await store.edges_of_documents(org, namespace, uris, namespace=namespace)
            await stamp(
                [
                    e
                    for e in found
                    if e.source_name == source_name and e.source_uri.endswith(uri_suffix)
                ]
            )
        else:
            out.after = after
            while page := await store.edges_of_source(
                org, namespace, source_name, after=out.after, limit=MARK_PAGE, uri_suffix=uri_suffix
            ):
                await stamp(page)
                if not out.complete:
                    # An edge rewritten since its read, or a page the holds' reader left: the
                    # next call reads this page again.
                    break
                out.after = (page[-1].key[4], page[-1].source_uri)
                if len(page) < MARK_PAGE:
                    break
                if stop is not None and stop():
                    out.complete = False
                    break
    out.held, out.pending = sorted(kept), sorted(pending)
    return out


async def _readable(org: str, namespaces: Collection[str]) -> set[str]:
    """The namespaces the caller may read: a count never names a decision in another
    (`_admitted_heads` then leaves out the rows of these it is not served)."""
    return {
        ns
        for ns in sorted(namespaces)
        if await row_in_scope(org, ns, Role.VIEWER, hides_answer=False)
    }


async def _restored_rows(
    org: str, heads: Mapping[MemoryKey, MemoryRow], edges: Sequence[LineageEdge]
) -> set[MemoryKey]:
    """The keys of the `retired` `edges` whose own row is served already and whose own edges
    mark a person's restore (`restore_marked_by`): `memory.restore` writes no edge. A
    document's restore leaves such a row and its edge as they are, and counts it in none, so
    the cascade's next pass keeps the restore on the edges (R8), or releases them once every
    document is back (R11). A row a restore of another of its documents brought back marks
    none, and its edge here turns live as the restore turns it: read here when it was back
    before the read, and by `_restore_one` when it came back after. One read of those rows'
    edges, none when no edge names such a row."""
    keys = sorted(
        {e.key for e in edges if e.key in heads and served(heads[e.key]) and _own(heads[e.key], e)}
    )
    if not keys:
        return set()
    every = await store.edges_of_decisions(org, keys)
    return {k for k in keys if restore_marked_by(heads[k], every.get(k, []))}


def _own(head: MemoryRow, e: LineageEdge) -> bool:
    return str(head.memory_id) == e.memory_id


async def restorable_counts(
    org: str, doc_namespace: str, deleted: Mapping[str, datetime]
) -> dict[str, RestorableCounts]:
    """uri → what restoring that deleted document (`deleted`: uri → when it was deleted)
    brings back, over the decisions in namespaces the caller may read whose row its label
    scope admits (`_admitted_heads`) and the edges their current row was mined from: its
    `retired` edges (any age; those retired within MEMORY_RESTORE_WINDOW are restorable) and
    the `live` edges of the served unfrozen rows the cascade will retire for it (restorable
    until the deletion plus the window). An earlier incarnation's edge restores nothing, a
    frozen row is kept rather than retired, a row a person restored is back
    (`_restored_rows`), and an edge marked for privacy is purged: none of them counts. With
    a caller, the request's store figures are held back before the first read
    (`_hold_figures`)."""
    if not deleted:
        return {}
    _hold_figures()
    edges = [
        e
        for e in await store.edges_of_documents(org, doc_namespace, list(deleted))
        if e.state in ("retired", "live") and e.cause not in PRIVACY_CAUSES
    ]
    readable = await _readable(org, {e.key[0] for e in edges})
    heads = await _admitted_heads(
        org, {e.key for e in edges if e.key[0] in readable}, include_tombstoned=True
    )
    own = [e for e in edges if e.key in heads and heads[e.key].memory_id == e.memory_id]
    back = await _restored_rows(org, heads, [e for e in own if e.state == "retired"])
    live: dict[MemoryKey, list[LineageEdge]] = defaultdict(list)
    for e in own:
        if e.state == "live":
            live[e.key].append(e)
    frozen = await _frozen_alone(org, doc_namespace, set(deleted), live, heads)
    now = utc_now()
    by_uri: dict[str, list[tuple[LineageEdge, datetime | None]]] = defaultdict(list)
    for e in own:
        # ClickHouse answers naive UTC times; every time here is compared aware.
        if e.state == "retired":
            if e.key in back:
                continue
            end = as_aware_utc(e.changed_at) + MEMORY_RESTORE_WINDOW if e.changed_at else None
            by_uri[e.source_uri].append((e, end if end is not None and end > now else None))
        elif frozen.get(e.key) is False:
            end = as_aware_utc(deleted[e.source_uri]) + MEMORY_RESTORE_WINDOW
            by_uri[e.source_uri].append((e, end))
    out: dict[str, RestorableCounts] = {}
    for uri, got in by_uri.items():
        ends = [end for _e, end in got if end is not None]
        out[uri] = RestorableCounts(
            retired=sum(e.state == "retired" for e, _end in got),
            restorable=len(ends),
            until=min(ends, default=None),
            ids=tuple(sorted(e.memory_id for e, end in got if end is not None))[
                :RESTORABLE_IDS_MAX
            ],
        )
    return out


# "back": the row was found served, brought back by another call after the read.
RestoreOutcome = Literal["restored", "replaced", "expired", "deferred", "back"]


async def restore_for_document(
    org: str, doc_namespace: str, source_uri: str
) -> tuple[int, int, int]:
    """(restored, replaced, expired) of the decisions the cascade retired for this document
    whose row the caller is served, at most RESTORE_DECISIONS_MAX of them in key order:
    those it restores and counts. A retired decision the caller is not served, in a
    namespace it may not read or left out by its label scope (`_admitted_heads`), is neither
    restored nor counted, and no audit row names it: memory.restore restores no row its
    caller is not served, and the cascade's next pass revives it only once every own
    document is live, while an own edge's retirement is within MEMORY_RESTORE_WINDOW and
    `decision_cascade_enabled` is on (R3).
    Reads only `retired` edges (never a refused one) and skips those with their own privacy
    cause, which the cascade purges, and those whose row a person restored
    (`_restored_rows`). An earlier incarnation's edge counts `replaced`: memory.restore
    restores the key's head, a later row mined from another document. An edge whose row is
    gone counts in none, as in `restorable_counts`, and so does a restore that failed: its
    edge stays `retired`, and the cascade's next pass revives the row under the same
    conditions (R3). Each row is restored under its review lease, taken without waiting: a
    busy one defers the decision, as the revive does. Its edge here is stamped a document's
    restore first (`_restore_stamped`), and the edges of the rows back are turned live in
    one write over the stamped versions: a write that does not land leaves the row
    answering to its documents, never as a person's restore. A row read tombstoned with its
    edge unstamped that its restore finds served was brought back by another call after
    the read: by another document's restore when another own edge is live or stamped, and
    it is restored and counted; else by a person's perhaps, and its stamp is cleared and it
    counts in none, as a row a person restored does (`_restore_one`). With a caller, the
    request's store figures are held back before the first read (`_hold_figures`)."""
    _hold_figures()
    edges = [
        e
        for e in await store.edges_of_documents(org, doc_namespace, [source_uri])
        if e.state == "retired" and e.cause not in PRIVACY_CAUSES
    ]
    if not edges:
        return 0, 0, 0
    readable = await _readable(org, {e.key[0] for e in edges})
    heads = await _admitted_heads(
        org, {e.key for e in edges if e.key[0] in readable}, include_tombstoned=True
    )
    # The cap is taken after the decisions the caller is not served are left out, so none
    # of them takes the place of one it is served, and after those a person restored.
    back = await _restored_rows(org, heads, edges)
    shown = sorted(
        (e for e in edges if e.key in heads and not (e.key in back and _own(heads[e.key], e))),
        key=lambda e: (e.key, e.memory_id),
    )
    counted = shown[:RESTORE_DECISIONS_MAX]
    sem = asyncio.Semaphore(RESTORE_CONCURRENCY)
    versions: dict[MemoryKey, int] = {}

    async def one(e: LineageEdge) -> tuple[RestoreOutcome, LineageEdge | None]:
        if str(heads[e.key].memory_id) != e.memory_id:
            return "replaced", None  # an earlier incarnation's edge
        async with sem:
            try:
                return await _restore_stamped(org, e, versions, read_served=served(heads[e.key]))
            except Exception as err:  # noqa: BLE001 — one decision's failure must not fail the others
                log.warning("restore of decision %s failed: %s", e.memory_id, err)
                degradations.partial("knowledge.restore", "decisions_deferred", err)
                return "deferred", None

    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(one(e)) for e in counted]
    results = [t.result() for t in tasks]
    restored = [stamped for r, stamped in results if r == "restored" and stamped is not None]
    # Conditional on each stamped edge's version: one rewritten since stays as stored, and
    # the cascade judges it. A write that does not land leaves the stamp on the row's edge,
    # so the row answers to its documents (`lineage.restore_marked`).
    await store.set_edge_state(
        restored, state="live", judged_version={e.key: versions.get(e.key, 0) for e in restored}
    )
    await _audit_restored(org, restored)
    outcomes = [r for r, _stamped in results]
    return outcomes.count("restored"), outcomes.count("replaced"), outcomes.count("expired")


async def _restore_stamped(
    org: str, e: LineageEdge, versions: dict[MemoryKey, int], *, read_served: bool
) -> tuple[RestoreOutcome, LineageEdge | None]:
    """`_restore_one` of the edge's row under the decision's review lease, the edge stamped
    a document's restore first (`stamp_restore`), unless another writer holds a live
    record of the key (restoring would serve the decision twice): the outcome, with the
    stamped edge when the row is back, for the live write. The lease is taken without
    waiting: a busy one defers the decision before anything is written, noted with
    `_LEASE_BUSY`, so 200 busy leases add no wait to the request."""
    from server.memory.app.decision_review import review_lease

    if await other_writer(org, e.key[0], e.key[4]):
        return "replaced", None
    held = False
    try:
        async with review_lease(org, e.memory_id, wait_s=0):
            held = True
            answer = await _stamp_and_restore(org, e, versions, read_served=read_served)
    except OverloadedError:
        if held:
            raise
        degradations.partial("knowledge.restore", "decisions_deferred", _LEASE_BUSY)
        return "deferred", None
    return answer


async def _stamp_and_restore(
    org: str, e: LineageEdge, versions: dict[MemoryKey, int], *, read_served: bool
) -> tuple[RestoreOutcome, LineageEdge | None]:
    """Under the decision's review lease: stamp the edge, then `_restore_one` of its row. A
    stamp that does not land (the edge moved since the read) restores nothing and defers
    it. Any other outcome clears the stamp, and so does a restore that raised while the row
    reads as not served after it (`_clear_unless_back`): a stamp left on a row no restore
    brought back would read a person's later restore of it as a document's. On a row
    another call brought back the clear is strict (`clear_served_stamps`)."""
    stamped = await stamp_restore([e])
    if stamped is None:
        degradations.partial("knowledge.restore", "decisions_deferred", "edge moved")
        return "deferred", None
    try:
        outcome = await _restore_one(org, e, versions, read_served=read_served)
    except Exception:
        await _clear_unless_back(org, stamped)
        raise
    if outcome == "back":
        await clear_served_stamps(stamped)
        return outcome, None
    if outcome != "restored":
        await clear_restore_stamps(stamped)
        return outcome, None
    return outcome, stamped[0]


async def stamp_restore(edges: Sequence[LineageEdge]) -> list[LineageEdge] | None:
    """Stamp the own `retired` `edges` a document's restore is to turn live
    (`DOCUMENT_RESTORE`) before it restores their row, each over its read version with its
    cause and pass kept: the edges at their new version, or None when one moved since the
    read, and the caller restores nothing. A stamp that landed beside one that did not
    stays on the tombstoned row, and the cascade's next pass clears it."""
    written = 0
    for (cause, pass_id), group in _by_cause(edges).items():
        written += await store.set_edge_state(
            group, state="retired", cause=cause, kept_by=DOCUMENT_RESTORE, pass_id=pass_id
        )
    if written < len(edges):
        return None
    return [replace(e, kept_by=DOCUMENT_RESTORE, version=e.version + 1) for e in edges]


async def clear_restore_stamps(stamped: Sequence[LineageEdge]) -> bool:
    """Clear the document restore's stamp on the `retired` edges `stamped` of a row no
    restore brought back, still tombstoned or past its restore window: whether every one
    was written. Best effort: a stamp left on a tombstoned row is cleared by the cascade's
    next pass that leaves the key as it is, or by a person's `memory.restore` before it
    writes the row (`clear_person_restore`). A row another call brought back is cleared
    strictly (`clear_served_stamps`)."""
    try:
        return await _write_clears(stamped) == len(stamped)
    except Exception as err:  # noqa: BLE001 — best effort: the pass or a person's restore clears a stamp on a tombstoned row
        log.warning(
            "clearing the restore stamp of decision %s failed: %s", stamped[0].memory_id, err
        )
        return False


async def clear_served_stamps(stamped: Sequence[LineageEdge]) -> None:
    """Clear the document restore's stamp on the `retired` edges `stamped` of a row its
    restore found served, brought back by another call after the read, a person's perhaps,
    so the row's edges mark that restore. No pass clears a stamp on a served row while one
    of its documents is gone, so a failed write raises. An edge rewritten since the stamp
    was cleared by a person's restore (`clear_person_restore`), or rewritten with the stamp
    kept by a privacy mark (`mark_source`): after a short write the row's edges are read
    again, with sequential consistency, and each of `stamped` that still carries the stamp
    is cleared at its new version. One that moves again raises RuntimeError."""
    if await _write_clears(stamped) == len(stamped):
        return
    e = stamped[0]
    with sequential_reads():
        edges = (await store.edges_of_decisions(e.org, [e.key])).get(e.key, [])
    named = {(s.address, s.memory_id) for s in stamped}
    still = [
        x
        for x in edges
        if (x.address, x.memory_id) in named
        and (x.state, x.kept_by) == ("retired", DOCUMENT_RESTORE)
    ]
    if still and await _write_clears(still) < len(still):
        raise RuntimeError(f"the restore stamp of decision {e.memory_id} moved again")


async def _write_clears(stamped: Sequence[LineageEdge]) -> int:
    """Clear the stamp on the edges `stamped`, each over its version with its cause and
    pass kept: the edges written, read back."""
    written = 0
    for (cause, pass_id), group in _by_cause(stamped).items():
        written += await store.set_edge_state(group, state="retired", cause=cause, pass_id=pass_id)
    return written


def _by_cause(edges: Sequence[LineageEdge]) -> dict[tuple[str, str], list[LineageEdge]]:
    groups: dict[tuple[str, str], list[LineageEdge]] = defaultdict(list)
    for e in edges:
        groups[(e.cause, e.pass_id)].append(e)
    return dict(sorted(groups.items()))


async def _clear_unless_back(org: str, stamped: Sequence[LineageEdge]) -> None:
    """After a restore that raised: clear the stamp unless the row reads served, which
    the restore may have written before it failed, so the row then answers to its
    documents. Best effort, as `clear_restore_stamps`."""
    e = stamped[0]
    try:
        head = (await _heads(org, [e.key], include_tombstoned=True)).get(e.key)
    except Exception as err:  # noqa: BLE001 — best effort: the cascade's next pass clears a stamp on a tombstoned row
        log.warning("reading decision %s after its failed restore failed: %s", e.memory_id, err)
        return
    if head is not None and str(head.memory_id) == e.memory_id and served(head):
        return
    await clear_restore_stamps(stamped)


async def _restore_one(
    org: str, e: LineageEdge, versions: dict[MemoryKey, int], *, read_served: bool
) -> RestoreOutcome:
    """memory.restore of the edge's row, unless its text was refused since. A row found
    live that read served (`read_served`), which a restore of another of its documents
    brought back, or whose edge read stamped, which a document's restore cut short brought
    back, is this restore's to finish. Any other row found live was brought back by another
    call after the read: by another document's restore when another own edge is live or
    carries a document restore's stamp (`_another_document_back`), which this restore
    finishes too; else by a person's restore perhaps: `back`, which counts in none."""
    out = await restore_row(org, e.key[0], e.key[4])
    if out is None:
        return "replaced"  # its text was deleted or blacklisted, or its key is pinned
    if out.expired:
        return "expired"
    if not out.restored:
        if out.memory_id != e.memory_id or out.redacted:
            return "replaced"
        if (
            not read_served
            and e.kept_by != DOCUMENT_RESTORE
            and not await _another_document_back(org, e)
        ):
            return "back"
    versions[e.key] = int(out.version or 0)
    return "restored"


async def _another_document_back(org: str, e: LineageEdge) -> bool:
    """Whether another own edge of the edge's row is `live` or carries a document
    restore's stamp, as a restore of another of its documents leaves the row it brought
    back: a person's restore writes no edge and clears a stamp before it writes the row
    (`clear_person_restore`). One read of the key's edges, with sequential consistency so
    a stamp written just before is seen."""
    with sequential_reads():
        edges = (await store.edges_of_decisions(org, [e.key])).get(e.key, [])
    return any(
        x.memory_id == e.memory_id
        and x.address != e.address
        and (x.state == "live" or (x.state, x.kept_by) == ("retired", DOCUMENT_RESTORE))
        for x in edges
    )


async def other_writer(org: str, namespace: str, memory_key: str) -> bool:
    """Another identity holds a live decision record under the key, so restoring the
    extractor's row would serve the decision twice."""
    writer = await records.live_writer_record(org, namespace, memory_key)
    return writer is not None and (writer.agent, writer.user_id, writer.session_id) != (
        EXTRACTOR_AGENT,
        "-",
        "-",
    )


async def restore_row(org: str, namespace: str, memory_key: str) -> MemoryRestoreOutput | None:
    """memory.restore of the extractor's row of the key; None when it is refused: its text
    by a deletion's content refusal or a blacklist pattern, each a 422, or the row beside
    the pinned one that holds its key (409 PINNED_CONFLICT). A write sent back because the
    key's head moved since its read (`HeadChangedError`: under Postgres, another replica's
    commit, a person's restore perhaps) wrote nothing, and is made once more, which finds
    that commit's row: a row found live answers as one another call brought back."""
    try:
        return await _restore_row_once(org, namespace, memory_key)
    except pg_memory.HeadChangedError:
        return await _restore_row_once(org, namespace, memory_key)


def document_restore_call() -> bool:
    """Whether this memory.restore is one a document's restore makes (`restore_row`)."""
    return _DOCUMENT_RESTORE_CALL.get()


async def _restore_row_once(
    org: str, namespace: str, memory_key: str
) -> MemoryRestoreOutput | None:
    from server.memory.app.restore import handle_memory_restore

    call = _DOCUMENT_RESTORE_CALL.set(True)
    try:
        return await handle_memory_restore(
            MemoryRestoreInput(
                org=org,
                namespace=namespace,
                agent=EXTRACTOR_AGENT,
                user_id="-",
                session_id="-",
                memory_key=memory_key,
            )
        )
    except ValidationError:
        return None
    except HTTPException as e:
        pinned = isinstance(e.detail, dict) and e.detail.get("code") == "PINNED_CONFLICT"
        if e.status_code != 422 and not pinned:
            raise
        return None
    finally:
        _DOCUMENT_RESTORE_CALL.reset(call)


async def clear_person_restore(org: str, key: MemoryKey, memory_id: str) -> None:
    """Before memory.restore undeletes the extractor's row `memory_id` of the decision
    `key`, under the key's write lock, outside a document's restore (`restore_row`): clear
    a document restore's stamp on the row's own `retired` edges, which a restore cut short
    between its stamp and the row left, so those edges mark this person's restore
    (`lineage.restore_marked`). No pass clears a stamp on a served row while one of its
    documents is gone, so a failed read or write raises and the restore writes nothing, and
    an edge rewritten since the read answers OverloadedError: a retry clears it. A document
    restore that stamped before this read misses the version this clear moved with its live
    write; one that stamps after it finds the row served and clears its stamp
    (`_restore_one`). One edge read, with sequential consistency so a stamp written just
    before is seen."""
    if document_restore_call():
        return
    with sequential_reads():
        edges = (await store.edges_of_decisions(org, [key])).get(key, [])
    stamped = [
        e
        for e in edges
        if e.memory_id == memory_id and (e.state, e.kept_by) == ("retired", DOCUMENT_RESTORE)
    ]
    if stamped and await _write_clears(stamped) < len(stamped):
        raise OverloadedError(
            "the decision's lineage changed during the restore; retry", retry_after_s=1
        )


async def _audit_restored(org: str, edges: Sequence[LineageEdge]) -> None:
    """One `decision.cascade` row per decision namespace, action `restored`."""
    from server.memory.app.provenance import writer_actor

    by_ns: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in edges:
        by_ns[e.key[0]].append(
            {
                "memory_id": e.memory_id,
                "action": "restored",
                "reason": "source_restored",
                "cause": e.cause,
                "address_sha256": address_sha256(e.source_uri),
                "doc_namespace": e.doc_namespace,
                "pass_id": "",
            }
        )
    for ns, subjects in sorted(by_ns.items()):
        await audit.emit_many(
            "decision.cascade",
            org=org,
            namespace=ns,
            actor=writer_actor(CASCADE_ACTOR),
            subjects=subjects,
        )
