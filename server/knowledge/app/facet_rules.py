"""The facets contributor of a derive (docs/architecture/links.md#facets): a source
profile's facet rules over one stored item's title, text and metadata, and the facet
values a worker's row declares (`entry_links.ENTRY_FACETS_KEY`) under the rules their
fields name. It reads the compiled patterns, the map lookups and the per-item bound its
input carries and no cache or setting, so a wave may run it in a worker thread with the
other contributors."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from server.knowledge.domain import facets, hidden_text, reference_rules
from server.knowledge.domain.entry_links import ENTRY_FACETS_KEY
from server.knowledge.domain.facets import (
    COUNT_PREFIX,
    EXPLAIN_SOURCES,
    INPUT_DERIVED,
    INPUT_TEXT,
    RULE_UNKNOWN,
    TEMPLATE_UNMATCHED,
    UNDECLARED_COUNT,
    FacetInput,
    FacetRule,
    FacetValue,
    FieldRule,
)
from server.knowledge.domain.item_links import Contribution, DeriveInput
from server.knowledge.domain.section_split import Section, detect_sections


def facets_contributor(item: DeriveInput) -> Contribution:
    """The item's facet values under its profile's facet rules, with their drops counted
    by reason on its record (`facet:<reason>`), and each template rule no generation of
    which matched and each stored rule of a kind this build does not read, whose live
    values the write keeps. A profile with no facet rule answers an empty result, so the
    write tombstones every other facet the item still holds. The rules read the text a
    read serves (`DeriveInput.text`), and give no value across a place where a passage
    was cut out of it, which no read serves; a value's span over it is kept as offsets
    into the stored text (`_at_stored`), as a read of the values places it. A field a
    worker's row declares is read by the rule of its id (`_declared`). An input with
    rules and no per-item bound (`DeriveInput.facet_limit`) raises ValueError, a caller's
    bug."""
    stored = item.profile
    rules, undeclared = _declared(stored.profile.facets, item.metadata)
    unread = stored.unread_facet_rules()
    undeclared_counts = {UNDECLARED_COUNT: undeclared} if undeclared else {}
    if not rules:
        return Contribution(
            facets=facets.FacetResult(unread=unread),
            counts={**_unread(len(unread)), **undeclared_counts},
        )
    if item.facet_limit is None:
        raise ValueError("a derive input that runs facet rules carries their per-item bound")
    # One character for one, a lone surrogate as `?`: RE2 reads UTF-8, and every span
    # stays an offset into the text read.
    title = reference_rules.prepare(item.title).text
    # The text is prepared, its code scanned and its sections detected once per item,
    # and only for the rules that read them: a profile of metadata and title rules reads
    # none of the text.
    code_read = any(facets.reads_code(r) for r in rules)
    sections_read = any(facets.reads_sections(r) for r in rules)
    text = ""
    sections: Sequence[Section] = ()
    code: Sequence[tuple[int, int]] = ()
    code_end: int | None = None
    if code_read or sections_read or any(facets.reads_fences(r) for r in rules):
        prepared = reference_rules.prepare(item.text)
        text = prepared.text
        if code_read:  # what a capture over the text skips
            code = reference_rules.code_spans(prepared)
            code_end = reference_rules.code_end(prepared)
        if sections_read:
            # The passages the text keeps blanked, offsets kept: a heading in one opens none.
            sections = detect_sections(hidden_text.blank_ranges(text, item.hidden))
    blocks = item.blocks.facet_blocks if item.blocks is not None else {}
    res = facets.extract(
        FacetInput(
            title,
            text,
            item.metadata,
            sections,
            item.hidden,
            code,
            code_end,
            joins=hidden_text.cut_points(item.cuts),
            blocks=blocks,
        ),
        rules,
        limit=item.facet_limit,
        compiled=item.facet_compiled,
    )
    counts: Counter[str] = Counter()
    for key, n in res.dropped.items():
        counts[f"{COUNT_PREFIX}{key.rpartition(':')[2]}"] += n
    if unmatched := sum(res.unmatched.values()):
        counts[f"{COUNT_PREFIX}{TEMPLATE_UNMATCHED}"] += unmatched
    counts.update(_unread(len(unread)))
    counts.update(undeclared_counts)
    values = [_at_stored(v, item.cuts) for v in res.values] if item.cuts else res.values
    return Contribution(facets=replace(res, values=values, unread=unread), counts=dict(counts))


def _declared(
    rules: Sequence[FacetRule], metadata: Mapping[str, Any]
) -> tuple[Sequence[FacetRule], int]:
    """`rules` with each rule whose id names a field the item's row declares
    (`ENTRY_FACETS_KEY`, as the put kept them) reading those values in place of its own
    input, so they are typed, bounded and counted as the rule's; and how many declared
    values no rule's id names, which are not stored."""
    fields = metadata.get(ENTRY_FACETS_KEY)
    if not isinstance(fields, Mapping) or not fields:
        return rules, 0
    ids = {r.id for r in rules}
    undeclared = sum(
        len(values) if isinstance(values, list) else 1
        for name, values in fields.items()
        if name not in ids
    )
    return [_reads_declared(r) if r.id in fields else r for r in rules], undeclared


def _reads_declared(r: FacetRule) -> FacetRule:
    """`r` reading the values the row declares under its id."""
    path = f"{ENTRY_FACETS_KEY}.{r.id}"
    return r.model_copy(update={"rule": FieldRule(kind="field", path=path)})


def _at_stored(v: FacetValue, cuts: tuple[tuple[int, int], ...]) -> FacetValue:
    """`v` with each span of the text read, its own or a derived value's sources'
    (`EXPLAIN_SOURCES`), as offsets into the stored text, which holds `cuts` that text
    leaves out (`hidden_text.stored_span`). A machine block's span is one into the text
    the block rules read already (`DeriveInput.block_text`), a write's stored text."""
    ex = v.explain
    if ex.get("input") != INPUT_DERIVED:
        return replace(v, explain=_explain_at_stored(ex, cuts))
    at = [_explain_at_stored(s, cuts) for s in ex[EXPLAIN_SOURCES]]
    return replace(v, explain={**ex, EXPLAIN_SOURCES: at})


def _explain_at_stored(ex: Mapping[str, Any], cuts: tuple[tuple[int, int], ...]) -> dict[str, Any]:
    if ex.get("input") != INPUT_TEXT or "block" in ex:
        return dict(ex)
    return {**ex, "span": list(hidden_text.stored_span(cuts, *ex["span"]))}


def _unread(n: int) -> dict[str, int]:
    return {f"{COUNT_PREFIX}{RULE_UNKNOWN}": n} if n else {}
