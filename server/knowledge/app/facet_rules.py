"""The facets contributor of a derive (docs/architecture/links.md#facets): a source
profile's facet rules over one stored item's title, text and metadata. It reads the
compiled patterns, the path lookups and the per-item bound its input carries and no
cache or setting, so a wave may run it in a worker thread with the other contributors."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import replace

from server.knowledge.domain import facets, hidden_text, reference_rules
from server.knowledge.domain.facets import (
    COUNT_PREFIX,
    RULE_UNKNOWN,
    TEMPLATE_UNMATCHED,
    FacetInput,
)
from server.knowledge.domain.item_links import Contribution, DeriveInput
from server.knowledge.domain.section_split import Section, detect_sections


def facets_contributor(item: DeriveInput) -> Contribution:
    """The item's facet values under its profile's facet rules, with their drops counted
    by reason on its record (`facet:<reason>`), and each template rule no generation of
    which matched and each stored rule of a kind this build does not read, whose live
    values the write keeps. A profile with no facet rule answers an empty result, so the
    write tombstones every other facet the item still holds."""
    stored = item.profile
    rules = stored.profile.facets
    unread = stored.unread_facet_rules()
    if not rules:
        return Contribution(facets=facets.FacetResult(unread=unread), counts=_unread(len(unread)))
    # One character for one, a lone surrogate as `?`: RE2 reads UTF-8, and every span
    # stays an offset into the stored text.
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
            # The hidden passages blanked, offsets kept: a heading the answer cuts opens none.
            sections = detect_sections(hidden_text.blank_ranges(text, item.hidden))
    blocks = item.blocks.facet_blocks if item.blocks is not None else {}
    res = facets.extract(
        FacetInput(title, text, item.metadata, sections, item.hidden, code, code_end, blocks),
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
    return Contribution(facets=replace(res, unread=unread), counts=dict(counts))


def _unread(n: int) -> dict[str, int]:
    return {f"{COUNT_PREFIX}{RULE_UNKNOWN}": n} if n else {}
