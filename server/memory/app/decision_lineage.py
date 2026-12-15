"""The lineage of mined decisions as the memory plane serves it: the edge the extractor
writes for each decision it records, the frozen rule over a row and its edge, the
document a citation names, and what a removal of documents would do to their decisions
(docs/architecture/decision-lineage.md). Other planes read lineage through here, never
through the store."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from server.auth.authz import row_in_scope
from server.knowledge.app import document_state
from server.knowledge.app.document_state import HeadFacts
from server.memory.domain.decision_schema import OUTCOME_KNOWN_TAG
from server.memory.domain.lineage import (
    DECIDABLE_STATUSES,
    ERASURE_CAUSE,
    FLAGS_MAX,
    QUOTES_MAX,
    CheckFlag,
    LineageEdge,
    MemoryKey,
    Quote,
    cut_quote,
    frozen_reason,
    item_time_of,
    item_type_of,
    origin_of,
    own_edges,
    parse_citation,
    pick_cited,
    quote_sha256,
    source_name_of,
)
from server.memory.domain.trust import row_content_sha256
from server.memory.store import MemoryRow, memory_rows_by_identity_keys
from server.memory.store import decision_sources as store
from server.operations.base import Role

# not a setting: a removal preview names at most this many documents (one dialog's page)
REMOVAL_EFFECTS_MAX = 1000
# The edge states a removal acts on: the others are not served.
_SERVED_EDGES = ("live", "kept")

DocRef = tuple[str, str]  # (doc_namespace, source_uri)


def memory_key_of(row: MemoryRow) -> MemoryKey:
    """The row's decision key: its identity without the org, as an edge names it."""
    return (row.namespace, row.agent, row.user_id, row.session_id, row.memory_key)


def _served(row: MemoryRow) -> bool:
    return row.tombstoned_at is None and row.status in DECIDABLE_STATUSES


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
) -> LineageEdge:
    """The `live` edge of an extractor row just written from a document: origin, item type
    and time from `doc_metadata`, the source name from its `_tags` and the uploader from
    its `_user_id` ('' when absent), `judged_version` the row's version, at most
    QUOTES_MAX quotes and FLAGS_MAX flags, each quote cut, and the outcome hash taken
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
        origin=origin_of(doc_metadata),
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


def differs(stored: LineageEdge, fresh: LineageEdge) -> bool:
    """A live edge of the row says other than what the extractor just mined."""
    return (stored.section, stored.doc_revision, stored.quotes, stored.source_name) != (
        fresh.section,
        fresh.doc_revision,
        fresh.quotes,
        fresh.source_name,
    )


def edge_wanted(stored: LineageEdge | None, row: MemoryRow, fresh: LineageEdge) -> bool:
    """Whether the row's edge at this address is to be written as `fresh`: none is stored
    (None), or the stored one may be replaced and names another row (an earlier
    incarnation's), is retired while the row is served, or is live and says other than
    what was just mined. A refused or erasure-marked edge stays, and so does the row's own
    kept edge."""
    if stored is None:
        return True
    if not replaceable(stored):
        return False
    if stored.memory_id != row.memory_id:
        return True
    if stored.state == "retired":
        return _served(row)
    return stored.state == "live" and differs(stored, fresh)


def stored_at(edges: Sequence[LineageEdge], ref: DocRef) -> LineageEdge | None:
    """The stored edge at a document's address; a deleted edge names no address."""
    return next((e for e in edges if e.address == ref and e.state != "deleted"), None)


def replaceable(stored: LineageEdge) -> bool:
    """Whether a fresh edge may replace the stored one at its address: neither a refused
    edge nor an erasure-marked one, which keeps its stamp."""
    return stored.state != "refused" and stored.cause != ERASURE_CAUSE


async def record_mined(
    org: str, mined: Sequence[tuple[MemoryRow, LineageEdge]]
) -> list[LineageEdge]:
    """Write the `live` edge of each row the extractor just wrote from a document, paired
    with its `fresh_edge`: one read of the rows' edges, one insert of the edges where none
    is stored at the address, and one rewrite, read back, per slice of the stored edges
    `edge_wanted` replaces, each over the version read. An edge at another address is
    never touched. Answers the fresh edges whose rewrite did not land: the stored edge
    moved since the read (an erasure stamp, which stays, or another writer's rewrite).
    Raises what a read or a write raises."""
    if not mined:
        return []
    stored = await store.edges_of_decisions(org, [fresh.key for _row, fresh in mined])
    new: list[LineageEdge] = []
    rewrites: list[tuple[LineageEdge, int]] = []
    for row, fresh in mined:
        at = stored_at(stored.get(fresh.key, ()), fresh.address)
        if at is None:
            new.append(fresh)
        elif edge_wanted(at, row, fresh):
            rewrites.append((fresh, at.version))
    await store.write_edges(new)
    return await store.rewrite_edges(rewrites)


def frozen_by(
    row: MemoryRow, edge: LineageEdge | None, *, content_author: str, outcome_tag: bool = True
) -> str:
    """Why the row stays when its document leaves (`lineage.frozen_reason`), or ''. An
    edge naming another row is an earlier incarnation's and reads as none. With
    `outcome_tag` False the row's outcome tag is not read, so the later reasons are: for
    a caller that reads the outcome from the decision's record. Never called for an
    author that was not read."""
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
    """uri → (unfrozen, frozen): the served decisions mined from it that its removal would
    retire or delete, and those it would keep as "source gone". A key with another live
    document, an unknown author, an earlier incarnation's edge here, or a namespace the
    caller may not read counts in neither."""
    if len(uris) > REMOVAL_EFFECTS_MAX:
        raise ValueError(f"at most {REMOVAL_EFFECTS_MAX} documents per removal preview")
    counts = dict.fromkeys(uris, (0, 0))
    called = set(uris)
    mined: dict[MemoryKey, list[LineageEdge]] = defaultdict(list)
    for e in await store.edges_of_documents(org, doc_namespace, list(called)):
        if e.state in _SERVED_EDGES:
            mined[e.key].append(e)
    readable = {
        ns: await row_in_scope(org, ns, Role.VIEWER, hides_answer=False)
        for ns in sorted({k[0] for k in mined})
    }
    keys = [k for k in mined if readable[k[0]]]
    heads = await _served_heads(org, keys)
    elsewhere = await _live_elsewhere(org, doc_namespace, called, heads)
    by_ns: dict[str, list[MemoryRow]] = defaultdict(list)
    for k, row in heads.items():
        if k not in elsewhere and all(e.memory_id == row.memory_id for e in mined[k]):
            by_ns[k[0]].append(row)
    for ns, rows in by_ns.items():
        authors = await store.content_authors(
            org, ns, [(r.memory_key, row_content_sha256(r)) for r in rows]
        )
        for row in rows:
            author = authors.get(row.memory_key)
            if author is None:
                continue
            k = memory_key_of(row)
            edge = next((e for e in mined[k] if e.state == "kept"), mined[k][0])
            frozen = frozen_by(row, edge, content_author=author) != ""
            for uri in {e.source_uri for e in mined[k]}:
                unfrozen, kept = counts[uri]
                counts[uri] = (unfrozen, kept + 1) if frozen else (unfrozen + 1, kept)
    return counts


async def _served_heads(org: str, keys: Sequence[MemoryKey]) -> dict[MemoryKey, MemoryRow]:
    """The served head of each key: a standing unserved row is in no count."""
    found = await memory_rows_by_identity_keys([(org, *k) for k in keys], sequential=True)
    return {k6[1:]: row for k6, row in found.items() if row.status in DECIDABLE_STATUSES}


def _in_call(edge: LineageEdge, doc_namespace: str, called: set[str]) -> bool:
    return edge.doc_namespace == doc_namespace and edge.source_uri in called


async def _live_elsewhere(
    org: str, doc_namespace: str, called: set[str], heads: Mapping[MemoryKey, MemoryRow]
) -> set[MemoryKey]:
    """The keys whose row also cites a live document outside the call."""
    if not heads:
        return set()
    every = await store.edges_of_decisions(org, list(heads))
    other: dict[MemoryKey, list[DocRef]] = {}
    for k, edges in every.items():
        refs = [
            e.address
            for e in own_edges(heads[k].memory_id, edges)
            if e.state != "deleted" and not _in_call(e, doc_namespace, called)
        ]
        if refs:
            other[k] = refs
    by_ns: dict[str, set[str]] = defaultdict(set)
    for refs in other.values():
        for ns, uri in refs:
            by_ns[ns].add(uri)
    live: set[DocRef] = set()
    for ns, uris in by_ns.items():
        found = await document_state.head_facts(org, ns, uris)
        live |= {(ns, uri) for uri, facts in found.items() if not facts.deleted}
    return {k for k, refs in other.items() if any(ref in live for ref in refs)}
