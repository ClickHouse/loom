"""Facets as the reads serve them (docs/architecture/links.md#facets).

An item's facet values as `knowledge.get` serves them: by field, each field's values
sorted, and with `explain: "facets"` where each value came from. Read beside the item's
other reads, inside the get's authorized path, so a mirrored item's facets are served
exactly when its text is, and answered once the answer's text is settled: a span
indexes the text it serves, and an answer that leaves part of the text out serves no
value read from that part. A search hit's, when `fields` names them, read beside the
page's other reads of its served hits.

A search's facet filters and counts (docs/features/knowledge.md#facets): the fields the
readable sources declare, a request's conditions resolved against them, and the counts
of each asked field over the count set, every readable item that passes the request's
filters and exact-text predicates, whatever the ranking. A mirrored copy counts only
under an access-list group the reader's plan admits, the groups judged as they are read
and bounded once judged; an admitted group past the bound, or one the counts cannot
judge, is left out and the answer says so.

A `knowledge.query` facets dataset (docs/features/knowledge.md#facet-aggregates): the same
count set over one namespace and its sources, grouped and aggregated by facet values in
one statement, with the share of its items holding each named field.

A field whose class the caller's access does not include (docs/architecture/sharing.md,
Field classes) is counted and grouped by under the one value `masked`, and a filter on its
values is refused (`field_masking.refuse_hidden_filters`). A count or a group-by over a
person-typed field is refused while a namespace the request reads denies person grouping
(`refuse_person_grouping`), whether or not its class is hidden: masking applies only to
the grouping a namespace allows. A filter on one person and an aggregate over the field
are not grouping and are never checked."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from contextlib import aclosing, nullcontext
from dataclasses import dataclass, replace
from typing import Any, Final, NamedTuple

from server.auth.fail_closed import keeping_unverified
from server.core import cut_deadline, pg
from server.core.background import retrieve_task
from server.core.ch import caller_shaped, class_timeout_s, query_tag, sequential_reads
from server.core.diagnostics import private_work
from server.core.errors import (
    LoomServerError,
    ScopeTooLargeError,
    ValidationError,
    refuse_unknown_source,
)
from server.core.listed_names import quoted_name, quoted_names
from server.core.logging_config import log_value
from server.core.read_envelope import REASON_WORDS, Applied, LegCoverage
from server.core.repo_base import _default_client
from server.embedding import get_embedder
from server.identity.app import facet_grouping
from server.knowledge.api.models_facets import (
    FacetCondition,
    FacetFieldCounts,
    FacetRange,
    FacetValueCount,
)
from server.knowledge.api.models_knowledge import KnowledgeFacetExplain, _SearchHit
from server.knowledge.api.models_query import (
    KnowledgeQueryInput,
    KnowledgeQueryOutput,
    QueryReceipt,
    QueryResultColumn,
)
from server.knowledge.app import (
    coverage_sources,
    field_masking,
    hit_documents,
    search,
    source_access,
)
from server.knowledge.app.datasets import json_value
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import facet_query, kinds
from server.knowledge.domain.access_list import from_json
from server.knowledge.domain.docset import DocSetFilter, FacetPredicate
from server.knowledge.domain.facet_counts import (
    DeclaredField,
    canonical_values,
    fold_counts,
    range_bound,
    range_column,
    unknown_facet,
)
from server.knowledge.domain.facets import (
    COUNT_PREFIX,
    EXPLAIN_SOURCES,
    INPUT_DERIVED,
    INPUT_TEXT,
    INPUT_TITLE,
    METADATA_INPUT,
    PERSON_TYPE,
    RULE_UNKNOWN,
)
from server.knowledge.domain.query import param_text
from server.knowledge.domain.source_profile import (
    BLOCKS_CLASS,
    FACETS_CLASS,
    SourceProfile,
    default_facets,
    digest_parts,
)
from server.knowledge.domain.sources import source_id_tag, source_tag
from server.knowledge.store import document_facets, source_rules
from server.knowledge.store import documents as documents_store
from server.knowledge.store import facet_query as facet_query_store
from server.knowledge.store.document_facets import FacetsRecord, ItemFacet, MirrorGroup
from server.knowledge.store.documents import DocumentRow
from server.memory.app.provenance import writer_actor
from server.observability import audit, metrics
from server.observability.genai import current_operation
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: the characters of an explained value's span a fetch quotes
EXCERPT_CHARS: Final = 160
# What a derivation record counts for each stored facet rule its derive did not read.
_UNREAD: Final = f"{COUNT_PREFIX}{RULE_UNKNOWN}"
# not a setting: what a search needs after its counts are stopped to answer its hits
# before its caller cuts it (`cut_deadline`): the wait for the coverage sources, then the
# render
CUT_RESERVE_S: Final = coverage_sources.GRACE_S + 0.15
# not a setting: the access lists one plan check of the counts judges, so a check of the
# ranked legs' copies, which the plan runs in turn with it, waits for one batch at most
ADMIT_BATCH: Final = 256

type Facets = dict[str, list[str]]
# The default facet rules of each kind that ships some (`KindSpec.default_profile`).
_KIND_DEFAULTS: Final[Mapping[str, SourceProfile]] = {
    k: s.default_profile
    for k, s in kinds.SPECS.items()
    if s.default_profile is not None and s.default_profile.facets
}
_TOO_MANY: Final = "facets read the declared fields of too many sources; narrow the namespaces"


@dataclass(frozen=True, slots=True)
class FacetsRead:
    """An item's live facet values as a fetch read them, by field then value, and for an
    explaining read (`explain`) or one whose answer leaves text out the item's derivation
    record, read first."""

    found: Sequence[ItemFacet]
    explain: bool = False
    record: FacetsRecord | None = None


async def read_facets(
    row: DocumentRow, *, explain: bool, leaves_text_out: bool = False
) -> FacetsRead | None:
    """The served row's live facet values, at most `knowledge_facets_per_item_max`, and
    with `explain`, or `leaves_text_out` (an answer that may leave part of the text out,
    whose values `item_facets` judges by revision), its derivation record; None for a row
    whose writer is no source's sync, as a derive tells
    (`item_links_write.written_by_source`), and before every replica runs the link writers
    (no read)."""
    # Imported here: the link writer imports the modules this one's importers import.
    from server.knowledge.app import item_links_write

    if not item_links_write.written_by_source(row) or not await item_links_write.links_open():
        return None
    org, ns, uri = row.org, row.namespace, row.source_uri
    limit = settings.knowledge_facets_per_item_max
    if not explain and not leaves_text_out:
        return FacetsRead(await document_facets.item_facets(org, ns, uri, limit=limit))
    # The record, then the values, each read with the writes acknowledged before it: a
    # derive writes its facet rows before its record, so the values hold every row of the
    # derive the record names, and a value older than it is one it left in place.
    with sequential_reads():
        record = await document_facets.facets_record(org, ns, uri, count=_UNREAD)
        found = await document_facets.item_facets(org, ns, uri, limit=limit)
    return FacetsRead(found, explain=explain, record=record)


async def fill_hit_facets(org: str, hits: Sequence[_SearchHit]) -> None:
    """Set each of `hits`' `facets` to its item's live facet values, by field, each
    field's values sorted, at most `knowledge_facets_per_item_max`, as a fetch serves
    them: one read of the stored addresses (`hit_documents.stored_at`, a mirrored hit's
    mirror row), `{}` for an item with none. Before every replica runs the link writers
    nothing is read and each stays None, as a fetch serves none."""
    # Imported here: the link writer imports the modules this one's importers import.
    from server.knowledge.app import item_links_write

    if not hits or not await item_links_write.links_open():
        return
    stored = [hit_documents.stored_at(h) for h in hits]
    found = await document_facets.items_facets(
        org, stored, limit=settings.knowledge_facets_per_item_max
    )
    for hit, at in zip(hits, stored, strict=True):
        hit.facets = found.get(at, {})


def item_facets(
    read: FacetsRead | None, row: DocumentRow, cuts: Sequence[tuple[int, int]] = ()
) -> tuple[Facets | None, list[KnowledgeFacetExplain] | None]:
    """The values `read_facets` read of the served row that the answer serves, by field,
    and for an explaining read one entry per value; (None, None) for no read and for an
    item with none served. An answer that leaves `cuts` of the stored text out (in order:
    hidden passages, and machine-written text under `machine_authored: exclude`) serves
    no value read from them (`_shown`). An entry gives its span, and quotes the text
    there, only when the value was read from the revision served: written at it, or
    written before it and confirmed by a derive of it (`_derived_whole`). A text span is
    an offset into the text the answer serves."""
    if read is None:
        return None, None
    whole = _derived_whole(read.record, row.revision)
    found = [f for f in read.found if _shown(f, row, cuts, whole=whole)] if cuts else read.found
    if not found:
        return None, None
    by_field: Facets = {}
    for f in found:  # read by field, then value
        by_field.setdefault(f.field, []).append(f.value)
    if not read.explain:
        return by_field, None
    return by_field, [_explained(f, row, cuts, whole=whole) for f in found]


def _shown(f: ItemFacet, row: DocumentRow, cuts: Sequence[tuple[int, int]], *, whole: bool) -> bool:
    """Whether an answer that leaves `cuts` of the stored text out serves `f`. One read
    from the title or the metadata, which the answer serves whole, is served. One read
    from the text is served only when it was read from the revision served at a span no
    cut overlaps: a value of another revision, which a derive of the served one did not
    confirm, may come from text that revision leaves out. One from an input this build
    does not know is never served. A derived value is served only when each value it
    was computed from would be, as its `sources` name them (`EXPLAIN_SOURCES`), judged at
    its own revision: a derive reads both from one text, and rewrites the derived value
    when a source's explain changes. One that names none, written by an earlier build,
    cannot be judged and is not served."""
    if f.explain.get("input") != INPUT_DERIVED:
        return _read_from_served(f.explain, f.revision, row, cuts, whole=whole)
    sources = f.explain.get(EXPLAIN_SOURCES)
    return (
        isinstance(sources, list)
        and bool(sources)
        and all(
            isinstance(s, Mapping) and _read_from_served(s, f.revision, row, cuts, whole=whole)
            for s in sources
        )
    )


def _read_from_served(
    ex: Mapping[str, Any],
    revision: int,
    row: DocumentRow,
    cuts: Sequence[tuple[int, int]],
    *,
    whole: bool,
) -> bool:
    """Whether the explain `ex` of a value written at `revision`, or of one of its
    sources, names something the answer serves: the title, a metadata path, or a text
    span of the revision served that no cut overlaps."""
    source = str(ex.get("input") or "")
    if source == INPUT_TITLE or source.startswith(METADATA_INPUT):
        return True
    if source != INPUT_TEXT or not _read_here(revision, row, whole=whole):
        return False
    span = _span(ex.get("span"))
    return span is not None and _served(span, cuts) is not None


def _read_here(revision: int, row: DocumentRow, *, whole: bool) -> bool:
    """Whether a value written at `revision` was read from the revision `row` serves:
    never a later revision's, which a derive may write after the item's read, nor an
    earlier one's that no derive of the served one gave."""
    return revision == row.revision or (whole and revision < row.revision)


def _derived_whole(record: FacetsRecord | None, revision: int) -> bool:
    """Whether the item's record says a derive of `revision` gave every live facet value:
    current at that revision, under the facets class or the blocks class (which digests
    the block, stack signature and dictionary rules), and having read every stored rule.
    Such a derive leaves a value it gives unchanged in place at the revision of its first
    write, and its span, which the diff compares, is the same in `revision`'s text."""
    if record is None:
        return False
    parts = digest_parts(record.profile_digest)
    return (
        record.state == "current"
        and record.revision == revision
        and bool(parts.get(FACETS_CLASS) or parts.get(BLOCKS_CLASS))
        and not record.counted
    )


def _explained(
    f: ItemFacet, row: DocumentRow, cuts: Sequence[tuple[int, int]], *, whole: bool
) -> KnowledgeFacetExplain:
    ex = f.explain
    source = str(ex.get("input") or "")
    # Only a span of the text served.
    here = _read_here(f.revision, row, whole=whole)
    span = _span(ex.get("span")) if here and source in (INPUT_TITLE, INPUT_TEXT) else None
    excerpt = None
    if span is not None:
        s, e = span  # into the stored title or text
        text = row.title if source == INPUT_TITLE else row.content
        if source == INPUT_TEXT:
            span = _served(span, cuts)
        if span is not None:
            excerpt = text[s:e][:EXCERPT_CHARS]
    entry, inputs = ex.get("entry"), ex.get("inputs")
    return KnowledgeFacetExplain(
        field=f.field,
        value=f.value,
        type=f.value_type,
        rule_id=f.rule_id,
        input=source,
        span=span,
        excerpt=excerpt or None,
        entry=entry if isinstance(entry, int) and not isinstance(entry, bool) else None,
        generation=str(ex["generation"]) if isinstance(ex.get("generation"), str) else None,
        inputs=[str(i) for i in inputs] if isinstance(inputs, list) else None,
        block=_text(ex, "block"),
        author=_text(ex, "author"),
        dataset=_text(ex, "dataset"),
        snapshot=_text(ex, "snapshot"),
    )


def _span(raw: object) -> tuple[int, int] | None:
    """A stored explain's `[start, end]`; None for anything else."""
    if (
        isinstance(raw, list)
        and len(raw) == 2
        and all(isinstance(x, int) and not isinstance(x, bool) for x in raw)
    ):
        return int(raw[0]), int(raw[1])
    return None


def _served(span: tuple[int, int], cuts: Sequence[tuple[int, int]]) -> tuple[int, int] | None:
    """`span` of the stored text as offsets into the served text, which leaves `cuts` out
    (in order): shifted by each cut before it; None when a cut overlaps it, so no offset
    says where a left-out passage sits."""
    s, e = span
    shift = 0
    for a, b in cuts:
        if b <= s:
            shift += b - a
        elif a < max(e, s + 1):
            return None
        else:
            break
    return s - shift, e - shift


# {field: how the sources in scope declare it}
type DeclaredFields = Mapping[str, DeclaredField]
# {(namespace, name): source id} of live sources
type Live = Mapping[tuple[str, str], str]


async def _live_sources(
    org: str,
    namespaces: Sequence[str],
    *,
    field: str,
    too_many: str,
    kinds: Collection[str] = (),
) -> dict[tuple[str, str], str]:
    """The live sources of `namespaces`, those of `kinds` alone when it names any, from
    the read a search's coverage makes and keeps (`coverage_sources.live_sources`). Past
    that read's bound, which `kinds` does not move, the request's `field` is refused with
    the caller's `too_many` text."""
    try:
        return await coverage_sources.live_sources(org, namespaces, kinds=kinds)
    except coverage_sources.SourcesOverBound as e:
        raise ScopeTooLargeError(too_many, field=field) from e


async def declared(
    org: str, namespaces: Sequence[str], *, sources: Collection[tuple[str, str]] | None = None
) -> dict[str, DeclaredField]:
    """{field: its declared value types and an enum's values} of the active facet rules
    of the live sources registered in `namespaces`, the caller's readable ones, or of
    those among them that `sources` names ((namespace, name) pairs a source filter
    selected) when given (`declared_of`)."""
    live = await _live_sources(org, namespaces, field="facets", too_many=_TOO_MANY)
    if sources is not None:
        live = {k: sid for k, sid in live.items() if k in sources}
    return await declared_of(org, live)


async def declared_of(org: str, live: Live) -> dict[str, DeclaredField]:
    """{field: its declared value types and an enum's values} of the active facet rules
    of the sources `live`, with the default rules of their kinds each one applies
    (`_default_fields`), the two read side by side: the rules from one statement per
    parameter's worth of them. A failed read raises, so a filter is never dropped unsaid;
    a field past the statement's bound reads as undeclared, which refuses."""
    if not live:
        return {}
    (found, cut), defaults = await asyncio.gather(
        source_rules.declared_facets(org, [(ns, name, sid) for (ns, name), sid in live.items()]),
        _default_fields(org, live),
    )
    if cut:
        log.warning("declared facet fields of org %s reached the read's bound", log_value(org))
    for field, decl in defaults.items():
        held = found.get(field, DeclaredField(frozenset()))
        found[field] = DeclaredField(held.types | decl.types, held.enum_values | decl.enum_values)
    return {field: decl for field, decl in found.items() if decl.types}


async def _default_fields(org: str, live: Live) -> dict[str, DeclaredField]:
    """{field: its value types and an enum's values} of the default facet rules the
    sources `live` apply, as a derive applies them (`source_profile.default_facets`):
    those of each source of a kind that ships some, from the source's own facet rules,
    read in one statement per parameter's worth of such sources, and none for the
    others."""
    out: dict[str, DeclaredField] = {}
    namespaces = sorted({ns for ns, _ in live})
    for kind, defaults in _KIND_DEFAULTS.items():
        of_kind = await _live_sources(
            org, namespaces, field="facets", too_many=_TOO_MANY, kinds=(kind,)
        )
        keys = [
            (ns, name, sid) for (ns, name), sid in of_kind.items() if live.get((ns, name)) == sid
        ]
        if not keys:
            continue
        own = await source_rules.facet_rule_keys(org, keys)
        for key in keys:
            ids, fields = own.get(key, (frozenset(), frozenset()))
            for rule in default_facets(defaults, ids, fields):
                held = out.get(rule.field, DeclaredField(frozenset()))
                listed = frozenset(rule.values or ()) if rule.type == "enum" else frozenset()
                out[rule.field] = DeclaredField(held.types | {rule.type}, held.enum_values | listed)
    return out


def predicates(
    raw: Mapping[str, FacetCondition], known: DeclaredFields
) -> tuple[FacetPredicate, ...]:
    """The request's facet conditions as predicates over the stored values, by field: a
    value or set as its canonical texts under every declared type of the field, a range
    as its typed column and bounds. A field no source in scope declares refuses with
    `unknown_facet`, and a value or range its types do not take with the reason
    `facet_counts.range_column` and `canonical_values` give."""
    out: list[FacetPredicate] = []
    for field in sorted(raw):
        decl = known.get(field)
        if decl is None:
            raise unknown_facet(field, known)
        cond = raw[field]
        if isinstance(cond, FacetRange):
            column, (value_type,) = range_column(field, decl.types)
            lo = None if cond.gte is None else range_bound(field, value_type, cond.gte)
            hi = None if cond.lte is None else range_bound(field, value_type, cond.lte)
            out.append(FacetPredicate(field, column=column, types=(value_type,), lo=lo, hi=hi))
        else:
            values = cond if isinstance(cond, list) else [cond]
            out.append(FacetPredicate(field, values=canonical_values(field, decl, values)))
    return tuple(out)


def count_fields(fields: Sequence[str], known: DeclaredFields | None) -> tuple[str, ...]:
    """The fields to count, each once in the order asked. More than
    `knowledge_facet_count_max_fields` refuses with `limit_exceeded`, a field no source in
    scope declares with `unknown_facet`; with `known` None, for a search that reads
    nothing, no field is compared with the declared ones."""
    asked = tuple(dict.fromkeys(fields))
    limit = settings.knowledge_facet_count_max_fields
    if len(asked) > limit:
        raise ValidationError(
            f"facet_counts names {len(asked)} fields; at most {limit} "
            "(knowledge_facet_count_max_fields)",
            reason="limit_exceeded",
            setting="knowledge_facet_count_max_fields",
            limit=limit,
            count=len(asked),
        )
    if known is not None:
        for field in asked:
            if field not in known:
                raise unknown_facet(field, known)
    return asked


async def refuse_person_grouping(
    org: str, namespaces: Sequence[str], fields: Sequence[str], known: DeclaredFields
) -> None:
    """Refuse, 422 `person_grouping_denied`, a count or a group-by over the fields of
    `fields` that `known` declares as person when a namespace of `namespaces`, the
    request's readable ones, denies person grouping: deny anywhere refuses the request,
    since leaving the namespace out would serve counts that look complete. Each denying
    namespace first gets an audit row naming the op and the fields, never a value, nor the
    namespace the request was addressed to, which that namespace's admins may not read; a
    lost row never turns the refusal into a grant. Nothing is read for a request that
    groups by no person field."""
    person = sorted({f for f in fields if f in known and PERSON_TYPE in known[f].types})
    if not person:
        return
    denied = await facet_grouping.denied_in(org, namespaces)
    if not denied:
        return
    actor, op = writer_actor(), current_operation()
    await asyncio.gather(
        *(
            audit.emit(
                "knowledge.person_grouping_refused",
                org=org,
                namespace=ns,
                actor=actor,
                subject={"op": op, "fields": person},
            )
            for ns in denied
        )
    )
    named = quoted_names(denied) or f"{len(denied)} namespaces"
    raise ValidationError(
        f"grouping by the person facet {quoted_name(person[0])} is denied in {named}; "
        "filter by one person instead, count or group by another field, or leave those "
        "namespaces out",
        reason="person_grouping_denied",
        fields=person,
        denied_in=list(denied),
    )


@dataclass(frozen=True)
class FacetAsk:
    """A search's facet conditions and counts, resolved before any search read."""

    filters: tuple[FacetPredicate, ...] = ()
    count_fields: tuple[str, ...] = ()
    count_values: int = 0
    # `facet_values` past its ceiling, served at the ceiling.
    applied: tuple[Applied, ...] = ()


async def resolve(
    org: str,
    namespaces: Sequence[str],
    facets: Mapping[str, FacetCondition] | None,
    fields: Sequence[str] | None,
    values: int | None,
    *,
    sources: Collection[tuple[str, str]] | None = None,
    selects_nothing: bool = False,
) -> FacetAsk:
    """A request's `facets`, `facet_counts` and `facet_values` resolved against the fields
    the sources of `namespaces` declare, those a source filter selected (`sources`) when
    it sent one, read once and only when either of the first two is set. Refuses before
    any search read: 422, a count over a person field that a namespace denies included,
    and 403 or, where a role the class rests on could not be read, 503 for a condition on
    a field hidden from the caller in a namespace whose items the search keeps: one of
    `namespaces`, or with `sources`, one a selected source is registered in
    (`field_masking.refuse_hidden_filters`). For a search whose source filter
    `selects_nothing`, no declared field is read: it keeps no condition, and each asked
    field counts empty (`counts`)."""
    if not facets and not fields:
        return FacetAsk()
    known = None if selects_nothing else await declared(org, namespaces, sources=sources)
    counted = count_fields(fields, known) if fields else ()
    filters = predicates(facets, known) if facets and known is not None else ()
    if filters:
        # A source's items, a mirrored copy's too, are masked by where it is registered.
        kept = namespaces if sources is None else sorted({ns for ns, _ in sources} & {*namespaces})
        masking = await field_masking.masking_for(org, kept)
        field_masking.refuse_hidden_filters(masking, filters)
    # The filters are checked first: only an otherwise valid request is refused for person
    # grouping and leaves its audit rows. A denied person field is refused whether or not
    # its class is hidden, so it is never counted under `masked`.
    if known is not None:
        await refuse_person_grouping(org, namespaces, counted, known)
    ceiling = settings.knowledge_facet_count_max_values
    applied: tuple[Applied, ...] = ()
    if fields and values is not None and values > ceiling:
        applied = (
            Applied(
                field="facet_values",
                requested=values,
                served=ceiling,
                setting="knowledge_facet_count_max_values",
            ),
        )
    return FacetAsk(
        filters=filters,
        count_fields=counted,
        count_values=min(values or ceiling, ceiling),
        applied=applied,
    )


@dataclass(frozen=True)
class CountSet:
    """The chunk terms that keep a search's count set, with their parameters, the mirrors
    whose admitted copies it holds, and why it may leave readable items out."""

    where: list[str]
    params: dict[str, Any]
    mirrors: tuple[str, ...]
    # Why readable items are left out: `access_lists`, `deadline` or `sources_unread`;
    # None when none is.
    partial: str | None


@dataclass(frozen=True)
class _Admission:
    mirrors: tuple[str, ...] = ()
    # (mirror, source id, list hash) of each admitted group
    admitted: tuple[tuple[str, str, int], ...] = ()
    # `<mirror>#<source id>` to the namespace the source is registered in
    home: tuple[tuple[str, str], ...] = ()
    partial: str | None = None


async def _filters_where(
    q: search.HybridSearchQuery, namespaces: tuple[str, ...]
) -> tuple[list[str], dict[str, Any]]:
    """The knowledge leg's chunk terms (`search._where`) of the filters-only query `q`
    over `namespaces`, without the ranking parameters it binds, which no count reads."""
    where, params = await search._where(replace(q, namespaces=namespaces), _default_client())
    for unused in ("q", "top_k"):
        params.pop(unused, None)
    return where, params


async def count_set(q: search.HybridSearchQuery, plan: ReadPlan | None) -> CountSet:
    """The count set of the filters-only query `q`: the chunks of its namespaces under the
    knowledge leg's own scope and filters, the copies an unverified source holds left
    out, and the copies in the mirrors of the plan's sources that one of the reader's
    admitted access-list groups holds. No ranking input moves it."""
    admission = await _admission(q, plan)
    # The copy-freshness term holds no mirror's copy: a mirror holds no assigned source,
    # and its copies are judged by their access lists.
    where, params = await _filters_where(q, tuple(sorted({*q.namespaces, *admission.mirrors})))
    if admission.mirrors:
        where.append(document_facets.admission_sql())
        params |= {
            "mirrors": list(admission.mirrors),
            "admitted": list(admission.admitted),
            "home_from": [k for k, _ in admission.home],
            "home_to": [v for _, v in admission.home],
        }
    return CountSet(where, params, admission.mirrors, admission.partial)


async def _admission(q: search.HybridSearchQuery, plan: ReadPlan | None) -> _Admission:
    """The access-list groups of the plan's mirrored copies that the count set holds: the
    first `knowledge_facet_count_access_lists_max` groups, largest first, whose one list
    the plan admits (`_judged`, as they are read off one statement) and, under the
    Postgres authority, that their committed head still carries. An admitted group past
    the bound, a group of two lists that share a hash or one whose list moved is left out
    (`access_lists`), and so are the groups not judged before the search nears its cut or
    their read its timeout (`deadline`); a plan whose sources or checks could not be read
    admits none (`sources_unread`)."""
    if plan is None or not plan.marked:
        return _Admission()
    if plan.unread or plan.failed:
        return _Admission(partial="sources_unread")
    sources = {k: v for k, v in plan.discovery_sources.items() if v in q.namespaces}
    if not sources:
        return _Admission()
    mirrors = tuple(sorted({ns for ns, _ in sources}))
    with query_tag("knowledge.facets.mirror_lists"), sequential_reads(), private_work():
        where, params = await _filters_where(q, mirrors)
        timeout_s = class_timeout_s("read")
        # Opened, read and closed in this block: the statement is sent when its first
        # group is asked for, and its stream slot is free before the counts are read.
        groups = document_facets.mirror_groups(
            where,
            params,
            mirrors=mirrors,
            source_tags=sorted({source_id_tag(sid) for _, sid in sources}),
            coarse=None if pg.enabled() else plan.discovery_keys(),
            observed_tags=plan.discovery_tags(),
            timeout_s=timeout_s,
        )
        async with aclosing(groups):
            judged = await _judged(plan, groups, timeout_s)
        if plan.failed or plan.unread:
            return _Admission(partial="sources_unread")
        current = await _committed(q.org, judged.kept)
    # A list the reader's plan refuses leaves out nothing readable; one never judged may.
    unjudged = judged.left_out or len(current) < len(judged.kept)
    return _Admission(
        mirrors=tuple(sorted({g.namespace for g in current})),
        admitted=tuple(sorted((g.namespace, g.source_id, g.list_hash) for g in current)),
        home=tuple(sorted((f"{m}#{sid}", home) for (m, sid), home in sources.items())),
        partial="deadline" if judged.cut else "access_lists" if unjudged else None,
    )


def _clock() -> float:
    """The clock a read of a count set's access lists is timed by."""
    return time.monotonic()


class _Judged(NamedTuple):
    """What `_judged` kept of a count set's access-list groups: the groups the plan
    admits, in the statement's order, up to the bound; whether groups were left unread or
    unjudged as the time ran out; and whether a group that may admit the reader was left
    out, an admitted one past the bound or one of two lists."""

    kept: list[MirrorGroup]
    cut: bool = False
    left_out: bool = False


async def _judged(plan: ReadPlan, groups: AsyncIterator[MirrorGroup], timeout_s: float) -> _Judged:
    """The first `knowledge_facet_count_access_lists_max` of `groups` that hold one list
    the plan admits (`ReadPlan.admits`), in the statement's order, judged `ADMIT_BATCH`
    at a time as they are read: the plan runs one check at a time, in the order they
    wait, so a check of the ranked legs' copies waits for one batch at most. The bound
    falls after the check, so a group whose list does not admit the reader takes no place
    in it. The read ends at the first admitted group past the bound, which is left out
    with the groups after it; a group of two lists is left out wherever it stands. The
    read also ends, keeping the groups admitted until then, once the search comes within
    `CUT_RESERVE_S` of its cut, where judging more would only hold back its hits, or the
    statement within it of the `timeout_s` it was sent with (0 is none). The time is
    tested before the first group of a batch is asked for and again before the batch is
    judged, so no group is asked of a statement whose time may have ended while a check
    ran. A plan that fails or cannot be read while judging keeps none."""
    limit = settings.knowledge_facet_count_access_lists_max
    ends = _clock() + timeout_s if timeout_s > 0 else math.inf

    def near_end() -> bool:
        return min(cut_deadline.left_s(), ends - _clock()) <= CUT_RESERVE_S

    kept: list[MirrorGroup] = []
    left_out = False
    while True:
        if near_end():
            return _Judged(kept, cut=True, left_out=left_out)
        batch: list[MirrorGroup] = []
        async for group in groups:
            batch.append(group)
            if len(batch) >= ADMIT_BATCH:
                break
        if not batch:
            return _Judged(kept, left_out=left_out)
        if near_end():
            return _Judged(kept, cut=True, left_out=left_out)
        single = [g for g in batch if g.lists == 1]
        left_out = left_out or len(single) < len(batch)
        admitted = await plan.admits([(g.namespace, g.source_id, g.access_json) for g in single])
        if plan.failed or plan.unread:
            return _Judged([])
        passed = [g for g in single if (g.namespace, g.source_id, g.access_json) in admitted]
        room = limit - len(kept)
        kept += passed[:room]
        if len(passed) > room:
            # Said as `access_lists`: a log here would be dropped as private work.
            return _Judged(kept, left_out=True)
        if len(batch) < ADMIT_BATCH:  # the groups ended
            return _Judged(kept, left_out=left_out)


async def _committed(org: str, groups: list[MirrorGroup]) -> list[MirrorGroup]:
    """`groups` whose list the committed head of their first copy still carries, under
    the Postgres authority, which may hold a newer list than the copy ClickHouse read;
    every group under the ClickHouse authority."""
    if not pg.enabled() or not groups:
        return groups
    by_mirror: dict[str, list[MirrorGroup]] = {}
    for g in groups:
        by_mirror.setdefault(g.namespace, []).append(g)
    out: list[MirrorGroup] = []
    for mirror, part in sorted(by_mirror.items()):
        heads = await documents_store.committed_lists(
            org, mirror, sorted({g.representative for g in part})
        )
        out += [
            g
            for g in part
            if g.representative in heads
            and from_json(heads[g.representative]) == from_json(g.access_json)
        ]
    return out


class CountsRead(NamedTuple):
    """What a counts read answered: the counts by field, why the count set may leave
    readable items out (`CountSet.partial`), and whether it holds mirrored copies."""

    counts: dict[str, FacetFieldCounts]
    partial: str | None = None
    mirrored: bool = False


async def counts(q: search.HybridSearchQuery, ask: FacetAsk, plan: ReadPlan | None) -> CountsRead:
    """The counts of the asked fields over the count set of the filters-only query `q`:
    one statement, whose time is recorded. Every value of a field hidden from the caller
    where it is stored, a mirror's copy as its namespace's, counts under `masked`. A query
    of no namespace, such as one whose source filter selects nothing, counts an empty set
    and runs none. A role check over the search's namespaces that could not verify counts
    its fields under `masked`, and its mark reaches the request through the private work
    a search with a mirror runs in (`fail_closed.keeping_unverified`)."""
    if not q.namespaces:
        return CountsRead(_field_counts((), ask.count_fields))
    cs = await count_set(q, plan)
    with keeping_unverified():
        masking = await field_masking.masking_for(q.org, [*q.namespaces, *cs.mirrors])
    asked = set(ask.count_fields)
    began = time.monotonic()
    with query_tag("knowledge.facets.counts"), private_work() if cs.mirrors else nullcontext():
        rows = await document_facets.counts(
            cs.where,
            cs.params,
            fields=ask.count_fields,
            values=ask.count_values,
            mirrors=bool(cs.mirrors),
            masked=[(ns, f) for ns, f in masking.pairs() if f in asked],
        )
    metrics.record_facet_query("counts", (time.monotonic() - began) * 1000)
    field_masking.record_aggregate(masking, asked)
    return CountsRead(_field_counts(rows, ask.count_fields), cs.partial, bool(cs.mirrors))


def _field_counts(
    rows: Iterable[Mapping[str, Any]], fields: Sequence[str]
) -> dict[str, FacetFieldCounts]:
    """The counts statement's `rows` as the answer's counts of `fields` (`fold_counts`)."""
    return {
        field: FacetFieldCounts(
            values=[FacetValueCount(value=v, count=n) for v, n in fold.values],
            other_count=fold.other_count,
            distinct_values=fold.distinct_values,
            missing=fold.missing,
        )
        for field, fold in fold_counts(rows, fields).items()
    }


@dataclass(frozen=True)
class Counted:
    """What a search's facet counts answered: the counts, or None when they could not be
    read, the coverage leg that says what they left out (None when nothing), whether the
    request's mirrored copies went unread, which leaves out the hits' too, and whether
    the counts hold mirrored copies."""

    counts: dict[str, FacetFieldCounts] | None = None
    leg: LegCoverage | None = None
    mirrors_unread: bool = False
    mirrored: bool = False

    def without_mirrors(self) -> Counted:
        """The counts of an answer that serves its ordinary hits alone, its mirrored ones
        having lost their proof: counts that hold mirrored copies are withdrawn, the leg
        `unavailable` (`sources_unread`), so no count stands for a copy the answer judged
        unservable."""
        if not self.mirrored:
            return self
        leg = LegCoverage(leg="facet_counts", state="unavailable", reason="sources_unread")
        return Counted(None, leg, self.mirrors_unread)


async def joined(task: asyncio.Task[CountsRead] | None, plan: ReadPlan | None) -> Counted:
    """The counts' outcome once the hits are rendered. A refusal of the request (below
    500) is raised; a failed read leaves the hits served and the counts unavailable,
    under the error's code. Counts still running `CUT_RESERVE_S` before the caller cuts
    the search (`cut_deadline.left_s`) are stopped and answered `cut_off` (`deadline`),
    so they never cost the search its hits."""
    if task is None:
        return Counted()
    try:
        await cut_deadline.wait_before_cut([task], CUT_RESERVE_S)
    finally:  # a search cut or cancelled here, or counts past the cut, leave none running
        if not task.done():
            await stop_counts(task)
    mirrors_unread = plan is not None and plan.marked and (plan.failed or plan.unread)
    if task.cancelled():
        cut = LegCoverage(leg="facet_counts", state="cut_off", reason="deadline")
        return Counted(None, cut, mirrors_unread)
    found: CountsRead | None
    try:
        found = task.result()
        reason = found.partial
    except LoomServerError as e:
        if e.status_code < 500:
            raise
        found, reason = None, e.code
    except Exception:  # a failed count must not fail the search's hits
        log.warning("facet counts failed", exc_info=True)
        found, reason = None, "INTERNAL_ERROR"
    if found is None:
        unread = LegCoverage(leg="facet_counts", state="unavailable", reason=reason)
        return Counted(None, unread, mirrors_unread)
    leg = LegCoverage(leg="facet_counts", state="partial", reason=reason) if reason else None
    return Counted(found.counts, leg, mirrors_unread, found.mirrored)


async def stop_counts(task: asyncio.Task[Any] | None) -> None:
    """Stop the counts of a search that failed, was cancelled or reached its cut: none is
    left running."""
    if task is None:
        return
    task.cancel()
    await asyncio.wait([task])
    retrieve_task(task)  # taken, not raised: the search's own failure is the one raised


def _text(explain: Mapping[str, Any], key: str) -> str | None:
    """A string the stored explanation records under `key`; None without one."""
    v = explain.get(key)
    return v if isinstance(v, str) and v else None


# What a facets dataset's plan narrows by when a statement passes a caller-shaped ceiling.
_NARROW: Final = "a filter, fewer sources or kinds, or fewer fields"


async def _selected_sources(
    org: str, namespace: str, names: Sequence[str], kinds: Sequence[str]
) -> Live:
    """The live sources of `namespace` a facets dataset reads: those `names` and `kinds`
    name, both holding, and every one when neither names any. A name that is no live
    source of the namespace, of one of `kinds` when it names any, refuses with
    `unknown_source` and the names of those sources close to it."""
    live = await _live_sources(
        org,
        [namespace],
        field="datasets",
        # Every live source of the namespace is read before `sources` and `kinds` select.
        too_many="a facets dataset reads the declared fields of the namespace's live "
        "sources, and it holds more than one read takes",
        kinds=kinds,
    )
    if not names:
        return live
    refuse_unknown_source(names, {name for _, name in live}, kinds=kinds)
    return {k: sid for k, sid in live.items() if k[1] in names}


def _source_tags(sources: Live) -> list[str]:
    """The tags that mark the copies of `sources` (`copy_tag`): a namespace source's
    copies carry `source:<name>` in its namespace, a mirrored source's carry
    `source-id:<id>` in its mirror. Both tags are sent for every source, so the access
    mode each was registered under is not read. In a mirror the admission term
    (`document_facets.admission_sql`) keeps only the copies of admitted source ids, so
    a removed source's copies under the same name stay out."""
    return sorted(
        {t for (_, name), sid in sources.items() for t in (source_tag(name), source_id_tag(sid))}
    )


async def count_documents(input: KnowledgeQueryInput, plan: dict[str, Any]) -> KnowledgeQueryOutput:
    """Count across the same admitted chunks as facet counts, including items without facets."""
    filters = facet_query.document_filters(plan)
    if "text" in filters:
        await field_masking.refuse_hidden(input.org, [input.namespace], "knowledge.query")
    access = await source_access.prepare(input.org, [input.namespace])
    q = search.HybridSearchQuery(
        org=input.org,
        namespaces=(input.namespace,),
        embedding_model=get_embedder().model_name,
        query_vec=[],
        top_k=1,
        uri_prefixes=[filters["source_uri"]] if "source_uri" in filters else [],
        docset=DocSetFilter(contains=filters.get("text")),
    )
    cs = await count_set(q, access)
    mirrors = bool(cs.mirrors)
    sql = facet_query_store.document_count(
        cs.where, mirrors=mirrors, has_prefix=bool(q.uri_prefixes)
    )
    with (
        query_tag("knowledge.documents.count"),
        private_work() if mirrors else nullcontext(),
        caller_shaped(narrow="a longer text match or a narrower source_uri prefix"),
    ):
        (row,) = await facet_query_store.run(sql, cs.params, mirrors=mirrors)
    total = int(row["n"])
    return KnowledgeQueryOutput(
        columns=[QueryResultColumn(name=input.aggregates[0].name, type="number")],
        rows=[[json_value(total)]],
        complete=cs.partial is None,
        incomplete=[f"documents: some items are left out ({REASON_WORDS[cs.partial]})"]
        if cs.partial
        else [],
        receipt=QueryReceipt(
            snapshots=[],
            plan=plan,
            sql=sql,
            params={k: param_text(v) for k, v in cs.params.items()},
            items=total,
        ),
    )


async def query(input: KnowledgeQueryInput, plan: dict[str, Any]) -> KnowledgeQueryOutput:
    """`knowledge.query` over a facets dataset: `plan`, the input as its receipt names it,
    resolved against the fields its sources declare, then one statement over the live
    facet values of the count set, every live readable item of the namespace (and of its
    mirrors, where the reader's plan admits a copy's access list) from those sources that
    passes the plan's filters. The statement and the presence of each field are read side
    by side under the caller-shaped ceilings: a plan that needs more fails rather than
    returning part of an aggregate. The receipt binds the plan, the statement and its
    parameters, the share of the items holding each field and how many were read; a count
    set that left readable items out says so in `incomplete`. A field hidden from the
    caller in the namespace is a hidden column (`facet_query.resolve_facets`): the
    namespace's mirrors hold copies of its own sources, which its declarations mask, so a
    field is hidden from the whole plan or not at all. A `where` that compares one's values
    is refused before the count set is read (`field_masking.refuse_hidden_filters`);
    `is_null` and `not_null` on it are served, as its `count` is."""
    facet_query.only_dataset(plan)  # a mixed plan is refused before any read
    (dataset,) = input.datasets
    narrowed = bool(dataset.sources or dataset.kinds)
    sources = await _selected_sources(
        input.org, input.namespace, dataset.sources or (), dataset.kinds or ()
    )
    known = await declared_of(input.org, sources)
    # The namespace the query names: an unverified role check hides its columns, and the
    # mark reaches the request through a synthesis's private work.
    with keeping_unverified():
        masking = await field_masking.masking_for(input.org, [input.namespace])
    fp = facet_query.resolve_facets(plan, known, hidden=masking.names(input.namespace).keys())
    field_masking.refuse_hidden_filters(masking, fp.filters)
    # A group-by over a person field a namespace denies is refused, a hidden one too:
    # it is never grouped under `masked`.
    await refuse_person_grouping(
        input.org,
        [input.namespace],
        [g.column.field for g in fp.groups if g.column is not None],
        known,
    )
    read_plan = await source_access.prepare(input.org, [input.namespace])
    q = search.HybridSearchQuery(
        org=input.org,
        namespaces=(input.namespace,),
        embedding_model=get_embedder().model_name,
        query_vec=[],
        top_k=1,
        tags=_source_tags(sources) if narrowed else [],
        docset=DocSetFilter(facets=fp.filters),
    )
    cs = await count_set(q, read_plan)
    sql, params = facet_query_store.compile_facet_plan(
        fp, cs.where, cs.params, mirrors=bool(cs.mirrors)
    )
    began = time.monotonic()
    with (
        query_tag("knowledge.facets.aggregate"),
        private_work() if cs.mirrors else nullcontext(),
        caller_shaped(narrow=_NARROW),
    ):
        # A task group: a statement that fails, past a ceiling or otherwise, cancels the
        # other rather than leaving it running, and fails the call with its own error.
        try:
            async with asyncio.TaskGroup() as tg:
                aggregated = tg.create_task(
                    facet_query_store.run(sql, params, mirrors=bool(cs.mirrors))
                )
                presence = tg.create_task(
                    document_facets.presence(
                        cs.where,
                        cs.params,
                        columns=[(c.field, c.type) for c in fp.columns],
                        mirrors=bool(cs.mirrors),
                    )
                )
        except ExceptionGroup as eg:
            first = eg.exceptions[0]
            raise first from first.__cause__
    rows, present = aggregated.result(), presence.result()
    metrics.record_facet_query("aggregate", (time.monotonic() - began) * 1000)
    field_masking.record_aggregate(masking, {o.column.field for o in fp.outputs if o.column})
    total = present.get("", 0)
    outputs = fp.outputs
    return KnowledgeQueryOutput(
        columns=[QueryResultColumn(name=o.name, type=o.type) for o in outputs],
        rows=[[json_value(r[f"c{i}"]) for i in range(len(outputs))] for r in rows[: input.limit]],
        truncated=len(rows) > input.limit,
        complete=cs.partial is None,
        incomplete=(
            [f"facets: some items are left out ({REASON_WORDS[cs.partial]})"] if cs.partial else []
        ),
        receipt=QueryReceipt(
            snapshots=[],
            plan=plan,
            sql=sql,
            params={k: param_text(v) for k, v in params.items()},
            coverage={
                c.field: round(present.get(c.field, 0) / total, 4) if total else 0.0
                for c in fp.columns
            },
            items=total,
        ),
    )
