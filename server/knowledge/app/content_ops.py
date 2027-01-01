"""The knowledge ops in Postgres mode, over the namespaces' content shards
(docs/architecture/content-shards.md#the-switch). Every document of a Postgres-mode
deployment lives on its namespace's content shard: `knowledge.get`, `knowledge.list`,
`knowledge.grep`, `knowledge.search` and `knowledge.outline` read there through
`shard_reads` and `content_search`, and a knowledge write's commit goes to its namespace's
writers (`content_documents`). Each op handler's Postgres-mode branch calls here; ClickHouse-
only and Loom Lite never import this module, and keep main's paths.

Each read resolves the caller's principals once from the request's read plan
(`access_scope.plan_principals`) and the request's label scope, and answers with main's
output model. An argument a shard read does not serve is refused before any read (422,
reason `not_on_content_shards`, naming each), so no caller is served a wider answer than it
asked for. `knowledge.search` with `known_as_of` is served with current passages, named in
`applied`: superseded versions' postings and code rows leave at supersession; a history
read of one document (`knowledge.get` with `revision`, `known_as_of` or
`include_superseded`) reads the version's retained head and segments. A namespace being
restored or erased is named in `coverage`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from pydantic import BaseModel

from server.core import label_scope
from server.core.cursors import decode_bound_key, encode_bound_key, not_issued
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.naming import is_mirror_name
from server.core.read_envelope import (
    Applied,
    Coverage,
    CoverageView,
    LegCoverage,
    finish_coverage,
)
from server.knowledge.api.models_grep import KnowledgeGrepInput, KnowledgeGrepOutput
from server.knowledge.api.models_knowledge import (
    KnowledgeGetInput,
    KnowledgeGetOutput,
    KnowledgeListInput,
    KnowledgeListOutput,
    KnowledgeOutlineInput,
    KnowledgeOutlineOutput,
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _KnowledgeListEntry,
    _SearchHit,
)
from server.knowledge.app import (
    access_scope,
    content_documents,
    content_search,
    document_reads,
    field_masking,
    grep,
    shard_reads,
    source_access,
)
from server.knowledge.app.readable import readable_namespaces
from server.knowledge.app.shard_reads import GrepPlace
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import mark_notes
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.domain.hidden_text import Served
from server.settings import settings

# The reason a refused argument answers with.
NOT_SERVED: Final = "not_on_content_shards"

# The arguments each read serves beside those every read takes (its input's bases: the
# reply budget, the audience and the per-item options): any other sent with a value other
# than its default is refused.
GET_SERVED: Final = frozenset(
    {
        "org",
        "namespace",
        "source_uri",
        "include_superseded",
        "known_as_of",
        "revision",
        "lines",
        "chars",
        "reply_unit",
        "fields",
        "include_hidden",
    }
)
LIST_SERVED: Final = frozenset(
    {"org", "namespace", "tags", "uri_prefix", "include_superseded", "limit", "cursor", "fields"}
)
GREP_SERVED: Final = frozenset(
    {
        "org",
        "namespace",
        "namespaces",
        "pattern",
        "mode",
        "ignore_case",
        "context",
        "limit",
        "cursor",
        "include_hidden",
    }
)
SEARCH_SERVED: Final = frozenset(
    {
        "org",
        "namespace",
        "query",
        "top_k",
        "namespace_scope",
        "namespaces",
        "search_mode",
        "lexical_weight",
        "known_as_of",
        "glossary",
        "glossary_namespaces",
        "coverage",
        "fields",
        "format",
        "snippet_chars",
        "include_hidden",
    }
)
OUTLINE_SERVED: Final = frozenset(
    {"org", "namespace", "source_uri", "section_path", "include_children", "include_hidden"}
)


def refuse_unserved(input: BaseModel, served: frozenset[str]) -> None:
    """Refuse (422, reason `not_on_content_shards`) each field of `input` sent with a value
    other than its default that neither `served` names nor one of its bases declares."""
    model = type(input)
    common = {name for base in model.__mro__[1:] for name in getattr(base, "model_fields", {})}
    unserved = sorted(
        name
        for name in input.model_fields_set - served - common
        if getattr(input, name) != model.model_fields[name].get_default(call_default_factory=True)
    )
    if unserved:
        raise ValidationError(
            f"not served on content namespaces yet: {', '.join(unserved)}",
            reason=NOT_SERVED,
            fields=unserved,
        )


async def _reader(org: str, namespaces: Sequence[str]) -> tuple[ReadPlan, frozenset[bytes]]:
    """The request's read plan over `namespaces` and the principals its reader reads as."""
    plan = await source_access.prepare(org, list(namespaces))
    return plan, await access_scope.plan_principals(plan)


def _mirror(plan: ReadPlan, namespace: str) -> ReadPlan | None:
    return plan if is_mirror_name(namespace) else None


def _coverage(legs: Iterable[LegCoverage], *, empty: bool, view: CoverageView) -> Coverage:
    """A search's coverage block from its legs' entries, completed as main's is."""
    found = Coverage(complete=True, legs=list(legs), summary="")
    return finish_coverage(found, empty=empty, view=view)


# -- knowledge.get ------------------------------------------------------------------------


async def get(input: KnowledgeGetInput, keep: frozenset[str] | None) -> KnowledgeGetOutput:
    """`knowledge.get` of one document: its current version, or the one `revision`,
    `known_as_of` or `include_superseded` names, as the caller reads it, paged as main
    pages it (`document_reads.fit_page`)."""
    refuse_unserved(input, GET_SERVED)
    org, namespace, uri = input.org, input.namespace, input.source_uri
    plan, principals = await _reader(org, [namespace])
    read = await shard_reads.get(
        org,
        namespace,
        uri,
        principals,
        revision=input.revision,
        known_as_of=input.known_as_of,
        include_superseded=input.include_superseded,
        include_hidden=input.include_hidden,
        labels=await label_scope.scope(org, [namespace]),
        mirror=_mirror(plan, namespace),
    )
    doc = read.document
    if doc is None:
        return KnowledgeGetOutput(found=False, source_uri=uri)
    output = KnowledgeGetOutput(
        found=True,
        source_uri=doc.source_uri,
        namespace=doc.namespace,
        title=doc.title,
        content=doc.text,
        tags=list(doc.tags),
        ingested_at=doc.ins_time,
        superseded=doc.state != "live",
        revision=doc.revision,
        source_class=doc.source_class,
        author_kind=doc.author_kind,
        content_sha256=doc.content_sha256 or None,
        source_link=doc.source_link or None,
        doc_version=doc.content_version,
        hidden_omitted=doc.omitted,
        hidden_note=mark_notes.hidden_omitted_note(doc.omitted),
        hidden_passages=document_reads.passages_out(doc.passages),
    )
    output._served = Served(text=doc.text, omitted=doc.omitted, passages=doc.passages, stale=False)
    await field_masking.mask_document(org, output, (doc.namespace, doc.source_uri))
    output._projection = keep
    document_reads.fit_page(output, input)
    return output


# -- knowledge.list -----------------------------------------------------------------------


def _list_scope(input: KnowledgeListInput) -> tuple[str, ...]:
    # `limit` is not in it: a page may change it.
    return (
        "knowledge.list",
        "content",
        input.org,
        input.namespace,
        json.dumps(sorted(input.tags)),
        json.dumps(sorted(input.uri_prefix)),
        "superseded" if input.include_superseded else "live",
    )


async def list_documents(input: KnowledgeListInput) -> KnowledgeListOutput:
    """`knowledge.list` of one namespace in document key order, a page of `limit` past the
    cursor: live documents (deleted ones too, `include_superseded`), under one of
    `uri_prefix` and carrying one of `tags` when given."""
    refuse_unserved(input, LIST_SERVED)
    org, namespace = input.org, input.namespace
    scope = _list_scope(input)
    after = _list_after(input.cursor, scope) if input.cursor else None
    _, principals = await _reader(org, [namespace])
    page = await shard_reads.list_page(
        org,
        namespace,
        principals,
        limit=input.limit,
        after=after,
        prefixes=input.uri_prefix,
        tags=input.tags,
        include_superseded=input.include_superseded,
        labels=await label_scope.scope(org, [namespace]),
    )
    rows = [
        _KnowledgeListEntry(
            namespace=namespace,
            source_uri=d.source_uri,
            title=d.title,
            source_class=d.source_class,
            tags=list(d.tags),
            ingested_at=d.ins_time,
            chunk_count=d.chunk_count,
            superseded=d.deleted,
        )
        for d in page.documents
    ]
    cursor = None if page.after is None else encode_bound_key(scope, page.after.hex())
    return KnowledgeListOutput(rows=rows, next_cursor=cursor)


def _list_after(cursor: str, scope: Sequence[str]) -> bytes:
    try:
        return bytes.fromhex(decode_bound_key(cursor, scope))
    except (TypeError, ValueError):
        raise not_issued() from None


# -- knowledge.grep -----------------------------------------------------------------------


async def grep_documents(input: KnowledgeGrepInput) -> KnowledgeGrepOutput:
    """`knowledge.grep` over the readable namespaces the request names, in document key
    order from the cursor, at most `limit` lines."""
    refuse_unserved(input, GREP_SERVED)
    org = input.org
    namespaces = await readable_namespaces(org, input.namespace, input.namespaces)
    scope = (
        "knowledge.grep",
        "content",
        org,
        input.mode,
        "i" if input.ignore_case else "c",
        input.pattern,
        *sorted(namespaces),
        *(("include_hidden",) if input.include_hidden else ()),
    )
    after = _grep_after(input.cursor, scope) if input.cursor else None
    _, principals = await _reader(org, namespaces)
    found = await shard_reads.grep(
        org,
        namespaces,
        principals,
        input.pattern,
        mode=input.mode,
        ignore_case=input.ignore_case,
        limit=input.limit,
        context=input.context,
        after=after,
        include_hidden=input.include_hidden,
        labels=await label_scope.scope(org, namespaces),
    )
    lines = [grep.grep_line(f) for f in found.lines]
    await field_masking.mask_grep_lines(org, lines)
    at = found.after
    cursor = (
        None
        if at is None
        else encode_bound_key(scope, json.dumps([at.ns_id, at.doc_key.hex(), at.line]))
    )
    return KnowledgeGrepOutput(
        lines=lines,
        truncated=at is not None,
        scanned_documents=found.scanned,
        next_cursor=cursor,
    )


def _grep_after(cursor: str, scope: Sequence[str]) -> GrepPlace:
    try:
        ns_id, key, line = json.loads(decode_bound_key(cursor, scope))
        if type(ns_id) is not int or type(line) is not int:
            raise ValueError(cursor)
        return GrepPlace(ns_id, bytes.fromhex(key), line)
    except (TypeError, ValueError):
        raise not_issued() from None


# -- knowledge.search ---------------------------------------------------------------------


async def search(input: KnowledgeSearchInput, namespaces: Sequence[str]) -> KnowledgeSearchOutput:
    """`knowledge.search` over `namespaces`, those the request's scope reads, as one content
    search (`content_search.search`): a page of `top_k` passages, fused from the vector
    and lexical legs, `semantic` weighing the lexical leg at nothing. `lexical` alone is
    not served. `known_as_of` is served with current passages, as its `applied` entry
    says."""
    refuse_unserved(input, SEARCH_SERVED)
    if input.search_mode == "lexical":
        raise ValidationError(
            "not served on content namespaces yet: search_mode lexical",
            reason=NOT_SERVED,
            fields=["search_mode"],
        )
    org = input.org
    plan, principals = await _reader(org, namespaces)
    answer = await content_search.search(
        org,
        namespaces,
        input.query,
        principals,
        limit=input.top_k,
        lexical_weight=0.0 if input.search_mode == "semantic" else input.lexical_weight,
        include_hidden=input.include_hidden,
        labels=await label_scope.scope(org, namespaces),
        mirrors={ns: plan for ns in namespaces if is_mirror_name(ns)},
        glossary=input.glossary,
        glossary_namespaces=input.glossary_namespaces,
    )
    applied = []
    if input.known_as_of is not None:
        applied.append(
            Applied(
                field="known_as_of",
                requested=input.known_as_of.isoformat(),
                served=None,
                reason="current_passages",
            )
        )
    hits = [_hit(h) for h in answer.hits]
    return KnowledgeSearchOutput(
        results=hits,
        embedding_model=settings.content_provider_model(),
        coverage=_coverage(answer.coverage, empty=not hits, view=input.coverage),
        glossary=answer.glossary,
        applied=applied,
    )


def _hit(h: content_search.ContentHit) -> _SearchHit:
    """A content search's passage as a search hit. The search keeps its fused score, not a
    vector distance: `score` ranks, and `distance` and `similarity` carry none."""
    return _SearchHit(
        source_uri=h.source_uri,
        chunk_idx=h.chunk,
        content=h.text,
        tags=list(h.tags),
        distance=1.0,
        similarity=0.0,
        namespace=h.namespace,
        title=h.title,
        score=h.score,
        doc_version=h.content_version,
        glossary_name=h.glossary_name or "",
    )


# -- knowledge.outline --------------------------------------------------------------------


async def outline(input: KnowledgeOutlineInput) -> KnowledgeOutlineOutput:
    """`knowledge.outline` of the current version of one document: its sections from the
    chunks its segments hold, each hidden one left out and counted unless shown or asked
    for with `include_hidden`."""
    refuse_unserved(input, OUTLINE_SERVED)
    org, namespace, uri = input.org, input.namespace, input.source_uri
    plan, principals = await _reader(org, [namespace])
    read = await shard_reads.outline(
        org,
        namespace,
        uri,
        principals,
        include_hidden=input.include_hidden,
        labels=await label_scope.scope(org, [namespace]),
        mirror=_mirror(plan, namespace),
    )
    found = read.outline
    if found is None:
        return KnowledgeOutlineOutput(found=False, source_uri=uri)
    chunks = [
        Chunk(idx=c.idx, text=c.text, section_path=c.section_path, char_start=c.char_start)
        for c in found.chunks
    ]
    labels = {c.idx: c.hidden_reason for c in found.chunks if c.hidden_reason}
    output = document_reads.outline_output(input, found.title, found.source_class, chunks, labels)
    output.hidden_omitted = found.hidden_omitted
    await field_masking.mask_outline(org, output, (namespace, uri))
    return output


# -- the writes ---------------------------------------------------------------------------


async def commit(
    rows: Sequence[Mapping[str, Any]],
    *,
    admission: DocumentAdmission,
    over: Mapping[str, int],
    texts: Mapping[str, content_documents.Text],
    built_from: Sequence[tuple[str, int]] = (),
) -> int:
    """A knowledge write's commit, where ClickHouse-only inserts through
    `documents.insert_many`: `rows`, one namespace's document rows, as one batch of its
    writers, each over the content version its writer read, `texts` the chunker's cut of
    each live row. A live row the required suites' read `admission` does not name is
    refused (503) before anything is sent, as main refuses it; one with no cut is its
    writer's bug (ValueError). The writers' step 2 refuses a held tombstone or a held
    document's dropped `source:<name>` tag. The rows written."""
    live = [r for r in rows if r.get("superseded_at") is None]
    if any(not admission.admits(r) for r in live):
        raise BackendUnavailableError("the document was not checked against the regression suites")
    uncut = [str(r["source_uri"]) for r in live if str(r["source_uri"]) not in texts]
    if uncut:
        raise ValueError(f"a content namespace's write stores text with no cut: {uncut[:3]}")
    await content_documents.commit(rows, over=over, texts=texts, built_from=built_from)
    return len(rows)


__all__ = [
    "GET_SERVED",
    "GREP_SERVED",
    "LIST_SERVED",
    "NOT_SERVED",
    "OUTLINE_SERVED",
    "SEARCH_SERVED",
    "commit",
    "get",
    "grep_documents",
    "list_documents",
    "outline",
    "refuse_unserved",
    "search",
]
