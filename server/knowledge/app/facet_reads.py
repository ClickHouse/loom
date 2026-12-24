"""An item's facet values as `knowledge.get` serves them (docs/architecture/links.md#facets):
by field, each field's values sorted, and with `explain: "facets"` where each value came
from. Read beside the item's other reads, inside the get's authorized path, so a
mirrored item's facets are served exactly when its text is, and answered once the
answer's text is settled: a span indexes the text it serves, and an answer that leaves
part of the text out serves no value read from that part."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from server.core.ch import sequential_reads
from server.knowledge.api.models_knowledge import KnowledgeFacetExplain
from server.knowledge.domain.facets import (
    COUNT_PREFIX,
    INPUT_DERIVED,
    INPUT_TEXT,
    INPUT_TITLE,
    METADATA_INPUT,
    RULE_UNKNOWN,
)
from server.knowledge.domain.source_profile import FACETS_CLASS, digest_parts
from server.knowledge.store import document_facets
from server.knowledge.store.document_facets import FacetsRecord, ItemFacet
from server.knowledge.store.documents import DocumentRow
from server.settings import settings

# not a setting: the characters of an explained value's span a fetch quotes
EXCERPT_CHARS: Final = 160
# What a derivation record counts for each stored facet rule its derive did not read.
_UNREAD: Final = f"{COUNT_PREFIX}{RULE_UNKNOWN}"

type Facets = dict[str, list[str]]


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


def item_facets(
    read: FacetsRead | None, row: DocumentRow, cuts: Sequence[tuple[int, int]] = ()
) -> tuple[Facets | None, list[KnowledgeFacetExplain] | None]:
    """The values `read_facets` read of the served row that the answer serves, by field,
    and for an explaining read one entry per value; (None, None) for no read and for an
    item with none served. An answer that leaves `cuts` of the stored text out (in order:
    hidden passages, and machine-written text under `machine_authored: exclude`) serves
    no value read from them (`_kept`). An entry gives its span, and quotes the text
    there, only when the value was read from the revision served: written at it, or
    written before it and confirmed by a derive of it (`_derived_whole`). A text span is
    an offset into the text the answer serves."""
    if read is None:
        return None, None
    whole = _derived_whole(read.record, row.revision)
    found = _kept(read.found, row, cuts, whole=whole) if cuts else read.found
    if not found:
        return None, None
    by_field: Facets = {}
    for f in found:  # read by field, then value
        by_field.setdefault(f.field, []).append(f.value)
    if not read.explain:
        return by_field, None
    return by_field, [_explained(f, row, cuts, whole=whole) for f in found]


def _kept(
    found: Sequence[ItemFacet], row: DocumentRow, cuts: Sequence[tuple[int, int]], *, whole: bool
) -> list[ItemFacet]:
    """The values of `found` an answer that leaves `cuts` of the stored text out serves.
    One read from the title or the metadata, which the answer serves whole, is kept. One
    read from the text is kept only when it was read from the revision served at a span
    no cut overlaps: a value of another revision, which a derive of the served one did
    not confirm, may come from text that revision leaves out. One from an input this
    build does not know is never kept. A derived value is kept only when every field it
    was derived from holds a row here and none lost a value, followed through derived
    inputs: a field with no row may have been cut off by the read's limit, or capped
    after the derive copied it, and a value whose inputs are not named cannot be judged."""
    held = {f.field for f in found}
    derived = [(i, f) for i, f in enumerate(found) if f.explain.get("input") == INPUT_DERIVED]
    withheld = {
        i
        for i, f in enumerate(found)
        if f.explain.get("input") != INPUT_DERIVED and not _shown(f, row, cuts, whole=whole)
    }
    lost = {found[i].field for i in withheld}
    grew = True
    while grew:  # a derived field can be derived from another
        grew = False
        for i, f in derived:
            inputs = _inputs(f)
            if i not in withheld and (
                not inputs or lost.intersection(inputs) or not held.issuperset(inputs)
            ):
                withheld.add(i)
                lost.add(f.field)
                grew = True
    return [f for i, f in enumerate(found) if i not in withheld]


def _shown(f: ItemFacet, row: DocumentRow, cuts: Sequence[tuple[int, int]], *, whole: bool) -> bool:
    """Whether `f`, a value not derived from other facets, was read from what the answer
    serves (`_kept`)."""
    source = str(f.explain.get("input") or "")
    if source == INPUT_TITLE or source.startswith(METADATA_INPUT):
        return True
    if source != INPUT_TEXT or not _read_here(f, row, whole=whole):
        return False
    span = _span(f.explain.get("span"))
    return span is not None and _served(span, cuts) is not None


def _inputs(f: ItemFacet) -> list[str] | None:
    """The fields a derived value was computed from; None when its explain names none."""
    inputs = f.explain.get("inputs")
    return [str(i) for i in inputs] if isinstance(inputs, list) else None


def _read_here(f: ItemFacet, row: DocumentRow, *, whole: bool) -> bool:
    """Whether `f` was read from the revision `row` serves: never a later revision's,
    which a derive may write after the item's read, nor an earlier one's that no derive
    of the served one gave."""
    return f.revision == row.revision or (whole and f.revision < row.revision)


def _derived_whole(record: FacetsRecord | None, revision: int) -> bool:
    """Whether the item's record says a derive of `revision` gave every live facet value:
    current at that revision, under the facets class, and having read every stored rule.
    Such a derive leaves a value it gives unchanged in place at the revision of its first
    write, and its span, which the diff compares, is the same in `revision`'s text."""
    return (
        record is not None
        and record.state == "current"
        and record.revision == revision
        and bool(digest_parts(record.profile_digest).get(FACETS_CLASS))
        and not record.counted
    )


def _explained(
    f: ItemFacet, row: DocumentRow, cuts: Sequence[tuple[int, int]], *, whole: bool
) -> KnowledgeFacetExplain:
    ex = f.explain
    source = str(ex.get("input") or "")
    # Only a span of the text served.
    here = _read_here(f, row, whole=whole)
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
