"""Field-class masking of what a read serves (docs/architecture/sharing.md, Field classes).

A facet field a source's profile declares with a class is classed in the namespace the
source is registered in. To a caller whose access there does not include the class
(`field_access.held`), its cells read `masked`, and so does every spelling of a value the
item holds under it (as stored, with every run of whitespace one space, in that form as a
heading is cleaned, and in the form quotes are compared in, each composed and decomposed,
and each of these with every character drawn as nothing written as `⟨U+XXXX⟩`), at any
revision, in every content field of the answer (`server.operations.content`). A
whole word is read in the text served, except in a text that spells cleaned headings
(`_CLEANED`) and in a heading line of any other text (`Terms.mask`), where a spelling is
found wherever its characters stand and each word it stands in reads `masked` with it; the
passage around a quote is also read in the stored words it was cut from
(`ItemMasking.as_cut`). A model nested in an answer that names another item (a link's node,
a replacing document) is masked by that item's values, a link's edge by the values of the
items it records, its two ends, every other item the link found at the address of either
end and every item that asserts the link, taken together, and a derived link's `projected`
by the item it was read from, the link's end. A mirrored copy is masked as its namespace's,
a derived shadow as its target's. Masking runs before the answer is built, so nothing
recorded from an answer holds a hidden value. A read whose masking cannot be decided
refuses (`FieldClassesUnavailable`); the answer of a write that is stored reads MASKED in
every text instead (`mask_written`). A read that masks nothing refuses the same way where a
class is hidden from it only in a namespace whose classes were read while a role they rest
on could not be (`Masking.unverified`): it may read the class.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import re
import unicodedata
from bisect import bisect_left
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from operator import itemgetter
from typing import Any, Final

from pydantic import BaseModel

from server.auth import field_access
from server.auth.fail_closed import keeping_unverified, noting_failures
from server.core import grant_cache
from server.core.ch import decision_reads, query_tag
from server.core.error_summary import error_summary
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    LoomServerError,
    ValidationError,
)
from server.core.field_classes import (
    MASKED,
    MIN_TERM_CHARS,
    NO_MASKING,
    Cut,
    Declaration,
    MaskedText,
    Masking,
    OrgClasses,
    Terms,
    defined,
    hidden_names,
    origin_source,
    text_terms,
)
from server.core.invisible_chars import escape_invisible
from server.core.listed_names import quoted_name
from server.core.naming import is_mirror_name, target_of
from server.core.ttl_cache import TtlCache
from server.knowledge.api.models_anchors import AutomaticOut, DraftOut, OpenDraftOut
from server.knowledge.api.models_covering import AnchoredSection, CheckoutLinesOut, HookMarkRow
from server.knowledge.api.models_discussion import (
    DiscussionDocument,
    DiscussionHit,
    DiscussionParticipant,
    LowConfidenceSpan,
    Turn,
)
from server.knowledge.api.models_drafts import KnowledgeDraftDecideOutput
from server.knowledge.api.models_grep import GrepLine
from server.knowledge.api.models_knowledge import (
    DocumentPassage,
    EntityOut,
    KnowledgeFacetExplain,
    KnowledgeGetOutput,
    KnowledgeListOutput,
    KnowledgeOutlineOutput,
    _CitedChunk,
    _KnowledgeListEntry,
    _OutlineEntry,
    _SearchHit,
)
from server.knowledge.api.models_links import GraphEdge
from server.knowledge.domain import doc_lines
from server.knowledge.domain.catalogue_declaration import CatalogueColumns
from server.knowledge.domain.citations import CutFrom, compared_text
from server.knowledge.domain.docset import FacetPredicate
from server.knowledge.domain.entity_catalog import catalogue_of
from server.knowledge.domain.facets import INPUT_TEXT, INPUT_TITLE
from server.knowledge.domain.grep_match import CUT, LINE_CHARS_MAX
from server.knowledge.domain.section_split import (
    _HTML_H,
    _atx_line,
    _clean_title,
    without_closing_hashes,
)
from server.knowledge.store import field_classes as store
from server.knowledge.store import mirrors
from server.knowledge.store import sources as sources_store
from server.live.domain.jsonrows import row_text, rows_sha256
from server.live.domain.model import JsonValue, LegResult, ResultTable
from server.memory.domain import prompt_fence
from server.observability import degradations, metrics
from server.operations.content import content_names
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: how deep a JSON value is walked for a hidden key; deeper values are
# replaced whole.
_JSON_DEPTH: Final = 8
# not a setting: the item values one read takes, per value an item holds now: values
# removed at earlier revisions are read too, so a past-time read masks them. Past the
# bound an item's texts read MASKED whole.
_REVISIONS_PER_VALUE: Final = 4
# (org, class) pairs a declaration names that this deployment does not define, warned of
# once per process.
_warned: set[tuple[str, str]] = set()
# (org, mirror) -> the namespace that owns it. A mirror's name is drawn at random when its
# namespace makes it and never names another, so an entry never goes stale.
_MIRROR_OWNERS: TtlCache[tuple[str, str], str] = TtlCache(
    math.inf, name="knowledge.mirror_owners", maxsize=10_000
)
# Fields the content census reads as ids or names that still spell the item's own text: a
# speaker's label, a participant's address, a glossary term's name.
_ITEM_TEXT: Final[Mapping[type[BaseModel], frozenset[str]]] = {
    Turn: frozenset({"speaker"}),
    DiscussionHit: frozenset({"speakers"}),
    DiscussionParticipant: frozenset({"email"}),
    _SearchHit: frozenset({"glossary_name"}),
}
# What a heading is cleaned of holds one of these (`section_split._clean_title`, with the
# closing `#` run and the heading id): a spelling without any is its own cleaned form.
_HEADING_MARKUP: Final = frozenset("<>`*#\x00")
# Left out of a cleaned form, which still holds them where the spelling holds one end of a
# pair: the emphasis and code marks, and those with the brackets of a tag or an autolink.
_PAIR_MARKS_OUT: Final = str.maketrans("", "", "*`")
_MARKS_OUT: Final = str.maketrans("", "", "*`<>")
# Stand before the first `>` of a spelling that begins inside the attributes of a tag
# (`_after_attributes`).
_ATTRIBUTE_MARKS: Final = frozenset("=\"'")
# The one `<hN>` tag a spelling that is no whole heading line, or the text after the
# attributes of a tag a spelling begins inside, begins or ends with.
_HEADING_TAG: Final = re.compile(r"^\s*<h[1-6][^>]*>|</h[1-6]>\s*$", re.IGNORECASE)
# Stands where a bracket is put beside a spelling (`_closed`): no blank, and a character
# no pattern of the heading cleaner reads, so the text around it is cleaned as it is
# around a bracket the cleaner leaves.
_UNREAD: Final = "\x01"
# Texts cut out of a longer one, which may begin or end inside a value (`Terms.mask`).
_WINDOWS: Final[Mapping[type[BaseModel], frozenset[str]]] = {
    DocumentPassage: frozenset({"content"}),
    KnowledgeFacetExplain: frozenset({"excerpt"}),
    _KnowledgeListEntry: frozenset({"content_preview"}),
}
# Content fields that spell headings as they are cleaned, where a letter can stand beside
# a value (`Terms.mask`, `cleaned`): a section's address, its path and the line that
# locates it, under these names in every model, and the fields of `_CLEANED` in theirs.
_CLEANED_NAMES: Final = frozenset({"section", "section_path", "location"})
# The lines of the file hook are no entry: each is composed around a location read as
# such a text, past the words that name a copied repository's file by its field, and is
# then read as a composed line (`_COMPOSED`), as the words Loom adds to it spell no
# heading (`covering._named`).
_CLEANED: Final[Mapping[type[BaseModel], frozenset[str]]] = {
    _OutlineEntry: frozenset({"path", "title", "address"}),
    AutomaticOut: frozenset({"off_sections"}),
    OpenDraftOut: frozenset({"clears_marks"}),
}
# Lines the file hook composes, which can hold `data` blocks: each is read as one text by
# whole words, with the marker words of its blocks left as composed
# (`ItemMasking.composed`). The lines of a document row are read so where `covering`
# composes them.
_COMPOSED: Final[Mapping[type[BaseModel], frozenset[str]]] = {
    HookMarkRow: frozenset({"line", "short_line"}),
    CheckoutLinesOut: frozenset({"changes", "still_names", "predates"}),
    AnchoredSection: frozenset({"edit_line", "edit_line_short"}),
}
# Mappings keyed by a text of the item and no cell's name: an entry whose key the
# item's masking replaces any of is left out, its value unread (`_whole_keyed`).
_TEXT_KEYED: Final[Mapping[type[BaseModel], frozenset[str]]] = {
    CheckoutLinesOut: frozenset({"still_names"}),
}

Item = tuple[str, str]  # (storage namespace, address)


class FieldClassesUnavailable(BackendUnavailableError):
    """503: the org's field class declarations could not be read or are more than one read
    takes, or a mirror's owner, the caller's grants or the values a read's items hold
    under a hidden field could not be read; nothing was served. (Values past one read's
    bound mask the items' texts whole.) A read that masks nothing also answers it where a
    class is hidden from the request only in a namespace whose classes were read while a
    role could not be (`_refused`). Resend after `retry_after_s`. Where an answer is
    served without the part that raised it, `degraded` names the reason alone
    (`noted_as`)."""

    noted_as = "field_classes_unavailable"

    def __init__(self) -> None:
        super().__init__(
            "The field classes of what this read serves could not be read, so nothing was "
            "served; try again in a few seconds.",
            retry_after_s=5,
            reason=self.noted_as,
        )


async def org_classes(org: str) -> OrgClasses:
    """The org's declarations, kept as a grant map is until a profile apply changes them."""
    return await grant_cache.org_value(grant_cache.FIELD_CLASSES, org, _load)


async def _load(org: str) -> OrgClasses:
    try:
        found = await store.declarations(org)
    except store.DeclarationsCapped:
        log.warning(
            "field class declarations passed %d; classed reads refuse", store.DECLARATIONS_MAX
        )
        raise FieldClassesUnavailable() from None
    except Exception as e:  # an unread declaration list refuses the read, never unmasks
        raise FieldClassesUnavailable() from e
    known = defined()
    for d in found:
        if d.cls not in known and (org, d.cls) not in _warned:
            _warned.add((org, d.cls))
            log.warning(
                "field class %s declared in namespace %s is not defined; its values stay masked",
                d.cls,
                d.namespace,
            )
    return OrgClasses.build(found)


async def check_declarations(org: str, adding: Sequence[Declaration], *, replacing: str) -> None:
    """422 `field_class_conflict` for the first of `adding` whose name its namespace holds
    under another class from a rule whose origin does not start with `replacing` (the
    rules the write replaces). Read fresh: a cached list could miss a declaration another
    process just wrote. A rule a removed source left keeps its class, as the source's
    documents can stay; the refusal names the source as removed, and the way to replace
    its rules."""
    if not adding:
        return
    try:
        current = OrgClasses.build(await store.declarations(org))
    except store.DeclarationsCapped:
        raise FieldClassesUnavailable() from None
    if found := current.conflicts(adding, replacing=replacing):
        d, other, origin = found[0]
        source = origin_source(origin)
        if source in await sources_store.active_names_in(org, [d.namespace]):
            held_by, fix = origin, f"change {origin} first"
        else:
            held_by = f"{origin}, a rule of the removed source {quoted_name(source)}"
            fix = (
                f"add a source named {quoted_name(source)} again: its first profile replaces "
                "the rules the removed one left"
            )
        raise ValidationError(
            f"field {quoted_name(d.name)} in namespace {quoted_name(d.namespace)} already "
            f"carries the class {quoted_name(other)} (from {held_by}); a field carries one "
            f"class in a namespace. Use {quoted_name(other)}, or {fix}.",
            reason="field_class_conflict",
            field=d.name,
            classes=sorted({d.cls, other}),
        )


async def masking_for(org: str, storage: Iterable[str]) -> Masking:
    """The names hidden from the caller in each storage namespace a read touches, and
    which of those namespaces had their classes read while a role they rest on could not
    be (`Masking.unverified`): a failed read `field_access.held` noted and answered past,
    with the classes the grant maps list. A mirror's owner or a grant that cannot be read
    raises `FieldClassesUnavailable`, as the declarations do."""
    classes = await org_classes(org)
    if not classes.by_namespace:
        return NO_MASKING  # the common case: one cached lookup
    try:
        scope = await _declaring(org, set(storage))
    except Exception as e:  # an unread owner refuses the read, never unmasks
        raise FieldClassesUnavailable() from e
    wanted = {s: classes.of(d) for s, d in scope.items() if classes.of(d)}
    if not wanted:
        return NO_MASKING
    declaring = sorted({scope[s] for s in wanted})
    try:
        # Each read in a task of its own, so it reports only the failed reads it noted and
        # leaves none in the request's context.
        read = await asyncio.gather(
            *(noting_failures(field_access.held(org, d)) for d in declaring)
        )
    except Exception as e:  # an unread grant refuses the read, never unmasks
        raise FieldClassesUnavailable() from e
    by_ns = dict(zip(declaring, read, strict=True))
    hidden = {s: names for s, d in wanted.items() if (names := hidden_names(d, by_ns[scope[s]][0]))}
    return Masking(hidden, frozenset(s for s in hidden if by_ns[scope[s]][1]))


async def _declaring(org: str, storage: set[str]) -> dict[str, str]:
    """Each storage namespace's declaring one: a mirror's namespace (an unknown mirror
    declares nothing, so maps to itself), a shadow's target, else itself."""
    found = sorted(s for s in storage if is_mirror_name(s))
    owners = {m: o for m in found if (o := _MIRROR_OWNERS.get((org, m))) is not None}
    if unknown := [m for m in found if m not in owners]:
        # It decides which declarations mask the mirror's copies.
        with query_tag("knowledge.field_classes.mirror_owners"), decision_reads():
            read = await mirrors.owners_of([(org, m) for m in unknown])
        for (_, m), owner in read.items():
            _MIRROR_OWNERS.put((org, m), owner)
            owners[m] = owner
    return {s: owners.get(s, s) if is_mirror_name(s) else target_of(s) for s in storage}


def _too_deep(depth: int) -> bool:
    """Whether a JSON container at `depth` lies past the walk's bound: it is replaced
    whole, and nothing under it is read."""
    return depth >= _JSON_DEPTH


@dataclass(slots=True)
class ItemMasking:
    """One served item's masking: its hidden names with their classes, the terms of the
    values it holds under them, the classes of those values, the read's count of what
    was replaced, by class, and whether its namespace's classes were read while a role
    they rest on could not be (`Masking.unverified`)."""

    hidden: Mapping[str, str]
    terms: Terms
    value_classes: frozenset[str]
    counts: Counter[str]
    unverified: bool = False

    def masked(
        self, text: str, *, cut: Cut = Cut.NONE, counted: bool = True, cleaned: bool = False
    ) -> MaskedText:
        """`text` masked, `cut` naming the sides it was cut out of a longer text on;
        `counted` False for a text whose cuts another served field already counts (a span
        of the content); `cleaned` for a text that spells headings as they are cleaned
        (`Terms.mask`)."""
        m = self.terms.mask(text, cut=cut, cleaned=cleaned)
        if counted:
            self.counts.update(m.classes)
        return m

    def as_cut(self, text: str, cut_from: Sequence[CutFrom]) -> MaskedText:
        """`text`, compared text cut on both sides, masked and counted once, with the
        word edges of each passage of `cut_from` read in the stored words it was cut
        from: the compared form can put a word character beside a value where the
        stored text has none. A passage that is its own stored words is masked in the
        text alone. Any other is served only where its part of the masked text stands
        in its stored words masked, compared and masked again; where it does not, or its
        stored words are not known, the whole text reads MASKED, under the classes the
        three masks found, else the classes of the item's values. A text that names no
        passage, and a passage that is empty or does not lie in the text, is read as one
        whose stored words are not known. An empty text, and the text of an item with no
        spelling, is masked as `masked` does."""
        served = self.terms.mask(text, cut=Cut.BOTH)
        unknown: Sequence[CutFrom] = [(0, len(text), None)]
        for start, end, source in (cut_from or unknown) if text and self.terms.spellings else ():
            if not 0 <= start < end <= len(text):
                source = None
            if source == text[start:end]:
                continue
            classes = self.value_classes
            if source is not None:
                stored = self.terms.mask(source, cut=Cut.BOTH)
                again = self.terms.mask(compared_text(stored.text), cut=Cut.BOTH)
                if served.text[served.at(start) : served.at(end, end=True)] in again.text:
                    continue
                classes = (served.classes | stored.classes | again.classes) or classes
            served = MaskedText(MASKED, ((0, len(text)),), frozenset(classes))
            break
        self.counts.update(served.classes)
        return served

    def text(self, text: str, *, cut: Cut = Cut.NONE, cleaned: bool = False) -> str:
        return self.masked(text, cut=cut, cleaned=cleaned).text

    def composed(self, line: str) -> str:
        """`line`, which Loom composed, read once as one text by whole words
        (`Terms.replaced`), with the marker words of the `data` blocks it holds
        (`prompt_fence.data_marker_words`) left as composed: the `<<data` or `<</data`
        and the code of each marker stand, and the label between them is read like the
        text around the block. A range of that read that lies inside one marker word
        replaces nothing. Any other reads MASKED in each piece of it outside the marker
        words (`_pieces`), so one that runs across a marker word reads MASKED on each
        side of it. The line is counted once, under the classes of the ranges that
        replaced something, and is returned itself when none did. A line of an item
        whose values could not all be read reads MASKED whole, markers included."""
        if self.terms.whole or not self.terms.spellings:
            return self.text(line)
        words = prompt_fence.data_marker_words(line)
        parts: list[str] = []
        classes: set[str] = set()
        at = 0
        for start, stop, found in self.terms.replaced(line):
            pieces = _pieces(words, start, stop)
            if pieces:
                classes |= found
            for piece_start, piece_stop in pieces:
                parts += [line[at:piece_start], MASKED]
                at = piece_stop
        if not parts:
            return line
        self.counts.update(classes)
        return "".join([*parts, line[at:]])

    def opt(self, text: str | None, *, cut: Cut = Cut.NONE) -> str | None:
        return None if text is None else self.text(text, cut=cut)

    def cell(self, name: str) -> bool:
        """Whether the cell under `name` is hidden, counted when it is."""
        cls = self.hidden.get(name)
        if cls is not None:
            self.counts[cls] += 1
        return cls is not None

    def record(self, surface: str) -> None:
        """Count what the masking replaced (`loom.read.masked_values`)."""
        _record(self.counts, surface)


def _pieces(words: Sequence[tuple[int, int]], start: int, stop: int) -> list[tuple[int, int]]:
    """The pieces of the range from `start` to `stop` of a line that lie outside `words`,
    the marker words of its `data` blocks (`prompt_fence.data_marker_words`, two for each
    marker), in order and none empty. The blank that leads a label, right after the first
    word of its marker, is in no piece, so a marker whose label is replaced still opens
    its block (`prompt_fence.has_fence`)."""
    pieces: list[tuple[int, int]] = []
    at = start
    # The words are in order and share no character: the first the range can touch is
    # the first that ends at or after `start`, and none after the first that begins at
    # or after `stop` is read.
    for n in range(bisect_left(words, start, key=itemgetter(1)), len(words)):
        word_start, word_stop = words[n]
        if word_start >= stop:
            break
        if word_start > at:
            pieces.append((at, word_start))
        # A label stands between the two words of its marker, after one blank.
        labelled = n % 2 == 0 and words[n + 1][0] > word_stop
        at = word_stop + 1 if labelled else word_stop
    if at < stop:
        pieces.append((at, stop))
    return pieces


@dataclass(slots=True)
class _Walk:
    """The masking of the items a page of answers serves, by where each is stored."""

    _by_item: Mapping[Item, ItemMasking]
    counts: Counter[str]
    # An answer's own address -> where its item is stored, where the two differ (a
    # mirrored copy): a model nested in the answer that records no place and names the
    # address names the stored item. A place a model records is looked up as recorded.
    stored: Mapping[Item, Item] = dataclasses.field(default_factory=dict)
    # The masking of an item `_by_item` does not hold: None, as it hides nothing, unless
    # the masking could not be read (`_unread`).
    default: ItemMasking | None = None

    def apply(self, m: BaseModel, item: ItemMasking | None, *, skip: Collection[str] = ()) -> None:
        """Mask `m`, which this read built, in place (`changes`)."""
        for name, value in self.changes(m, item, skip=skip).items():
            setattr(m, name, value)

    def changes(
        self, m: BaseModel, item: ItemMasking | None, *, skip: Collection[str] = ()
    ) -> dict[str, Any]:
        """Each field of `m` masking changes, with its masked value: a content field (and
        `_ITEM_TEXT`) under `item`, a model nested in it under the items it records or the
        item it names (`item_of`), or else `item`. A field that spells cleaned headings
        (`_CLEANED_NAMES`, `_CLEANED`) is read as one, and so is a line the file hook
        composes (`_COMPOSED`). A mapping keyed by a text of `item` (`_TEXT_KEYED`) is
        walked without the entries whose keys the masking replaces any of
        (`_whole_keyed`). A nested model that changes is copied, never changed in
        place, as a cache may share it. The fields of `skip` are the caller's."""
        kind = type(m)
        text = content_names(kind) | _ITEM_TEXT.get(kind, frozenset())
        windows = _WINDOWS.get(kind, frozenset())
        headings = _CLEANED_NAMES | _CLEANED.get(kind, frozenset())
        lines = _COMPOSED.get(kind, frozenset())
        keyed = _TEXT_KEYED.get(kind, frozenset())
        out: dict[str, Any] = {}
        for name in kind.model_fields:
            if name in skip:
                continue
            value = getattr(m, name)
            if isinstance(m, GraphEdge) and name == "projected":
                masked = self.values_of(value, m._projected_from)
            else:
                cut = Cut.BOTH if name in windows else Cut.NONE
                masked = self.value(
                    _whole_keyed(value, item) if item is not None and name in keyed else value,
                    item,
                    text=name in text,
                    cut=cut,
                    cleaned=name in headings,
                    composed=name in lines,
                )
            if masked is not value:
                out[name] = masked
        return out

    def value(
        self,
        v: Any,
        item: ItemMasking | None,
        *,
        text: bool,
        cut: Cut = Cut.NONE,
        cleaned: bool = False,
        composed: bool = False,
        depth: int = 0,
    ) -> Any:
        """`v` masked, `v` itself when nothing in it changes. Under `text`, a string is
        masked, as a text that spells cleaned headings under `cleaned` and as a line the
        file hook composes under `composed` (`ItemMasking.composed`), and a mapping's
        value under a hidden key reads MASKED, a list of values [MASKED]
        (`_masked_cell`); anything else only has the models in it walked, each field of
        a model read as its own model names it."""
        masker = item if text else None
        if isinstance(v, str):
            if masker is None:
                return v
            return masker.composed(v) if composed else masker.text(v, cut=cut, cleaned=cleaned)
        if isinstance(v, BaseModel):
            changes = self.changes(v, self.item_of(v, item))
            return v.model_copy(update=changes) if changes else v
        if not isinstance(v, list | tuple | dict):
            return v
        if _too_deep(depth):
            return MASKED if masker is not None else v
        if isinstance(v, dict):
            out = {
                k: _masked_cell(x)
                if masker is not None and masker.cell(str(k))
                else self.value(
                    x, item, text=text, cut=cut, cleaned=cleaned, composed=composed, depth=depth + 1
                )
                for k, x in v.items()
            }
            return v if all(out[k] is x for k, x in v.items()) else out
        items = [
            self.value(
                x, item, text=text, cut=cut, cleaned=cleaned, composed=composed, depth=depth + 1
            )
            for x in v
        ]
        return v if all(a is b for a, b in zip(items, v, strict=True)) else type(v)(items)

    def values_of(self, v: dict[str, list[str]] | None, at: Item | None) -> Any:
        """`v`, the facet values of the item stored at `at` by field (a derived link's
        `projected`), masked by that item's masking, whichever item the answer names
        them under or shows at that address: a hidden field's cell reads [MASKED], each
        other value is masked by the item's values. None, withheld, when `at` is unknown
        or its masking could not be read (`_unread`), as what they hide is not known."""
        if v is None:
            return v
        if at is None:
            return None
        if at not in self._by_item and self.default is not None:
            return None
        return self.value(v, self.at(at), text=True)

    def item_of(self, m: BaseModel, outer: ItemMasking | None) -> ItemMasking | None:
        """The masking of the items an edge records (`GraphEdge._masked_under`), joined;
        else that of the item stored where `m` records (`_stored_at`), whatever copy an
        answer shows at that address; else that of the item an answer serves at the
        address `m` names (`_address`, through `stored`); else `outer`'s."""
        if isinstance(m, GraphEdge) and m._masked_under:
            return self.joined(m._masked_under)
        placed: Item | None = getattr(m, "_stored_at", None)
        if placed is not None:
            return self.at(placed)
        named = _address(m)
        return outer if named is None else self.at(self.stored.get(named, named))

    def at(self, key: Item) -> ItemMasking | None:
        """The masking of the item stored at `key`, the one lookup of a walk."""
        return self._by_item.get(key, self.default)

    def joined(self, keys: Iterable[Item]) -> ItemMasking | None:
        """One masking for a model that carries the text of the items stored at `keys`:
        the names hidden in any of them and the spellings of them all, each under the
        class of the first of `keys` that holds it. A text is then masked in one pass, so
        a spelling of one item inside a longer one of another never splits it, and a cell
        under a hidden name is counted once. None when none of them hides a name. Each of
        `keys` is where an item is stored and names that item, whatever copy an answer
        shows at its address."""
        found = [m for key in dict.fromkeys(keys) if (m := self.at(key)) is not None]
        if len(found) < 2:
            return found[0] if found else None
        hidden: dict[str, str] = {}
        spellings: dict[str, str] = {}
        for m in found:
            for name, cls in m.hidden.items():
                hidden.setdefault(name, cls)
            for spelling, cls in m.terms.spellings.items():
                spellings.setdefault(spelling, cls)
        return ItemMasking(
            hidden,
            Terms(spellings, frozenset(c for m in found for c in m.terms.whole)),
            frozenset(c for m in found for c in m.value_classes),
            self.counts,
            any(m.unverified for m in found),
        )


def _masked_cell(v: Any) -> Any:
    """What a cell under a hidden name reads: [MASKED] for a list or tuple of values, so a
    typed answer (a hit's `facets`, a field to its values) keeps its shape, else MASKED."""
    return type(v)((MASKED,)) if isinstance(v, list | tuple) else MASKED


def _whole_keyed(lines: Mapping[str, Any], item: ItemMasking) -> Mapping[str, Any]:
    """`lines`, a mapping keyed by a text of the item (`_TEXT_KEYED`), without each
    entry whose key `item` replaces any of: the key is read by whole words and counted
    as any text is, and the entry's value is not read. `lines` itself when every entry
    stays."""
    kept = {key: line for key, line in lines.items() if not item.masked(key).cuts}
    return lines if len(kept) == len(lines) else kept


def _named(m: BaseModel) -> Item | None:
    """The item a model nested in an answer names: where it is stored, when it records
    that (`_stored_at`), else its address (`_address`); None for a model that names none."""
    stored: Item | None = getattr(m, "_stored_at", None)
    return stored if stored is not None else _address(m)


def _address(m: BaseModel) -> Item | None:
    """A model's `namespace` and its `source_uri` or `address`, None unless it has both."""
    ns = getattr(m, "namespace", None)
    uri = getattr(m, "source_uri", None) or getattr(m, "address", None)
    return (ns, uri) if isinstance(ns, str) and ns and isinstance(uri, str) and uri else None


def _refs(value: Any, out: set[Item], placed: set[Item], depth: int = 0) -> None:
    """Into `placed`, each place a model nested in `value` records: where its item is
    stored (`_stored_at`), where the items an edge records are (`GraphEdge._masked_under`)
    and where the item a derived link's `projected` was read from is. Into `out`, the
    address of each nested model that records no place (`_address`), which names the
    item an answer serves there."""
    if isinstance(value, BaseModel):
        if isinstance(value, GraphEdge):
            placed.update(value._masked_under)
            if value._projected_from is not None:
                placed.add(value._projected_from)
        for name in type(value).model_fields:
            v = getattr(value, name)
            _ref(v, out, placed)
            _refs(v, out, placed)
    elif isinstance(value, list | tuple | dict) and not _too_deep(depth):
        for v in value.values() if isinstance(value, dict) else value:
            _ref(v, out, placed)
            _refs(v, out, placed, depth + 1)


def _ref(v: Any, out: set[Item], placed: set[Item]) -> None:
    """The item of a nested model `v`: into `placed` the place it records, else into `out`
    the address it names; nothing for a value that is no model or names no item."""
    if not isinstance(v, BaseModel):
        return
    stored: Item | None = getattr(v, "_stored_at", None)
    if stored is not None:
        placed.add(stored)
    elif (named := _address(v)) is not None:
        out.add(named)


def _forms(spellings: Iterable[str]) -> Iterator[str]:
    """Each stored spelling of a value (`text_terms`) as two kinds of served text spell
    it, where that differs, each distinct form once: with every run of whitespace one
    space; for a spelling that holds markup, as a heading is cleaned (`section_split`),
    which is the spelling, also the heading text of one that is an ATX or `<hN>` heading
    line and, of any other, the spelling without the one `<hN>` tag it begins or ends
    with, also the text after the first `>` of a spelling that begins inside the
    attributes of a tag, as it stands and without the one `<hN>` tag it begins or ends
    with (`_after_attributes`), each without the inline markup, the closing `#` run and
    the heading id, each also as a heading is cleaned that closes a bracket the spelling
    leaves open at its start, at its end or at both (`_closed`), and each cleaned form
    without any `*` or backtick, and without any `*`, backtick, `<` or `>`, which one
    end of an emphasis pair, of a code span, of a tag or of an autolink leaves in it;
    and in the form quotes are compared in (`compared_text`), which the passage around a
    quote is cut from; and, for a spelling past ASCII, the spelling and each of these with
    its letters composed and with them decomposed (NFC, NFD). A form shorter than
    MIN_TERM_CHARS is left out, as a stored spelling that short is. The spelling and each
    form are also yielded with every character drawn as nothing written as `⟨U+XXXX⟩`
    (`escape_invisible`), as a line of the file hook writes one before a mask reads it."""
    for s in spellings:
        forms = [" ".join(s.split()), compared_text(s)]
        if not _HEADING_MARKUP.isdisjoint(s):
            atx, tagged = _atx_line(s), _HTML_H.match(s)
            texts = [without_closing_hashes(s)]
            if atx:
                texts.append(atx[1])
            elif tagged:
                texts.append(tagged.group(2))
            else:
                texts.append(_HEADING_TAG.sub("", s))
            texts += _after_attributes(texts[0])
            for text in dict.fromkeys(texts):
                # A text that holds no bracket leaves none open.
                closed = _closed(text) if "<" in text or ">" in text else ()
                for cleaned in (_clean_title(text), *closed):
                    unmarked = (cleaned.translate(m) for m in (_PAIR_MARKS_OUT, _MARKS_OUT))
                    forms += [cleaned, *(" ".join(u.split()) for u in unmarked)]
        if not s.isascii():
            forms += [unicodedata.normalize(to, f) for to in ("NFC", "NFD") for f in (s, *forms)]
        spelled = dict.fromkeys([s, *forms])
        for form in dict.fromkeys(w for f in spelled for w in (f, escape_invisible(f))):
            if form != s and len(form) >= MIN_TERM_CHARS:
                yield form


def _after_attributes(text: str) -> Iterator[str]:
    """The text after the first `>` of a spelling that begins inside the attributes of a
    tag, as it stands and without the one `<hN>` tag it begins or ends with: where the
    text before that `>` holds `=` or a quote and no `<`."""
    before, closes, after = text.partition(">")
    if closes and "<" not in before and not _ATTRIBUTE_MARKS.isdisjoint(before):
        yield after
        yield _HEADING_TAG.sub("", after)


def _closed(text: str) -> Iterator[str]:
    """`text` as a heading is cleaned with a `<` before it, a `>` after it and both: the
    forms of a spelling that holds one bracket of a tag or of an autolink, or one of each
    tag of a pair, whose heading holds the other. Each only where the cleaner reads every
    bracket put there, whatever other markup it cleans the text of: a bracket it leaves
    stands where `_UNREAD` does in the text cleaned with that character in its place."""
    for before, after in (("<", ""), ("", ">"), ("<", ">")):
        cleaned = _clean_title(f"{before}{text}{after}")
        kept_before = before and "<" + _clean_title(f"{_UNREAD}{text}{after}")[1:]
        kept_after = after and _clean_title(f"{before}{text}{_UNREAD}")[:-1] + ">"
        if cleaned not in (kept_before, kept_after):
            yield cleaned


async def _items(org: str, keys: Iterable[Item], counts: Counter[str]) -> dict[Item, ItemMasking]:
    """The masking of each item whose storage namespace hides a name from the caller; the
    values they hold under those names come from one read keyed by item and are looked
    for as stored (`text_terms`) and in their `_forms`. The stored spellings of an item
    come before every form, so a stored spelling keeps its class where a form of another
    value is the same text. When that read meets its bound the values are incomplete: no
    spelling is built, and the items' texts read MASKED whole."""
    keys = sorted(set(keys))
    if not keys:
        return {}
    with keeping_unverified():
        masking = await masking_for(org, {ns for ns, _ in keys})
    if masking.empty():
        return {}
    hiding = [k for k in keys if masking.names(k[0])]
    limit = len(hiding) * settings.knowledge_facets_per_item_max * _REVISIONS_PER_VALUE + 1
    try:
        rows = await store.item_values(org, hiding, masking.pairs(), limit=limit)
    except Exception as e:  # unread values refuse the read, never unmask it
        raise FieldClassesUnavailable() from e
    capped = len(rows) >= limit
    stored: dict[Item, list[tuple[str, str]]] = {}
    forms: dict[Item, list[tuple[str, str]]] = {}
    classes: dict[Item, set[str]] = {}
    for r in rows if not capped else ():
        cls = masking.names(r.namespace).get(r.field)
        if cls is not None:
            key = (r.namespace, r.source_uri)
            classes.setdefault(key, set()).add(cls)
            spellings = text_terms(r.value_type, r.value)
            stored.setdefault(key, []).extend((cls, s) for s in spellings)
            forms.setdefault(key, []).extend((cls, s) for s in _forms(spellings))
    out = {}
    for k in hiding:
        names, unverified = masking.names(k[0]), k[0] in masking.unverified
        if capped:
            every = frozenset(names.values())
            out[k] = ItemMasking(names, Terms.every(every), every, counts, unverified)
        else:
            terms = Terms.of([*stored.get(k, ()), *forms.get(k, ())])
            out[k] = ItemMasking(names, terms, frozenset(classes.get(k, ())), counts, unverified)
    return out


async def _page(
    org: str,
    answers: Sequence[tuple[Item, BaseModel]],
    *,
    also: Iterable[Item] = (),
    placed: Iterable[Item] = (),
) -> _Walk | None:
    """The masking of a page of answers, each with where its item is stored, of the items
    the models nested in them name by address, of `also`, and of the items stored at
    `placed` and at the places those models record (`_refs`); None when nothing they
    serve is hidden from the caller, which takes no read past the cached declarations of
    an org that has none."""
    keys = {key for key, _ in answers}
    refs = keys | set(also)
    places = set(placed)
    if not (refs or places) or not (await org_classes(org)).by_namespace:
        return None
    # An address another answer's item is stored at names that item.
    stored: dict[Item, Item] = {}
    for key, m in answers:
        if (own := _address(m)) is not None and own not in keys:
            stored.setdefault(own, key)
    for _, m in answers:
        _refs(m, refs, places)
    counts: Counter[str] = Counter()
    # A place a nested model records is where an item is stored: it names that item,
    # and no copy an answer shows at the same address.
    items = await _items(org, {stored.get(k, k) for k in refs} | places, counts)
    return _Walk(items, counts, stored) if items else None


async def _written_page(org: str, answers: Sequence[tuple[Item, BaseModel]]) -> _Walk | None:
    """`_page` for the answer of a write that is stored, which a refusal would say failed:
    a masking that cannot be read masks every text whole (`_unread`)."""
    try:
        return await _page(org, answers)
    except FieldClassesUnavailable as e:
        return _unread(e)


def _unread(e: FieldClassesUnavailable) -> _Walk:
    """The walk of an answer whose masking could not be read: every text it serves reads
    MASKED whole, counted nowhere, as what it hides is not known, and `degraded` names
    `field_classes_unread`."""
    degradations.partial("knowledge", "field_classes_unread", error_summary(e.__cause__ or e))
    every = defined()
    return _Walk({}, Counter(), default=ItemMasking({}, Terms.every(every), every, Counter()))


def _record(counts: Counter[str], surface: str) -> None:
    for cls, n in sorted(counts.items()):
        metrics.record_masked_values(cls=cls, surface=surface, n=n)


def _moved_turns[D: (DiscussionHit, DiscussionDocument)](d: D, text: MaskedText) -> D:
    """`d` with the offsets of its turns, its low-confidence spans and a document's
    program turns (`_machine_spans`) moved into the masked `text` they point into, which
    the answer's `range` counts."""

    def at(start: int, end: int) -> tuple[int, int]:
        return text.at(start), text.at(end, end=True)

    def moved[S: (Turn, LowConfidenceSpan)](s: S) -> S:
        start, end = at(s.char_start, s.char_end)
        return s.model_copy(update={"char_start": start, "char_end": end})

    out = d.model_copy(
        update={
            "turns": [moved(t) for t in d.turns],
            "low_confidence_spans": [moved(s) for s in d.low_confidence_spans],
        }
    )
    if isinstance(out, DiscussionDocument):
        out._machine_spans = tuple(at(start, end) for start, end in out._machine_spans)
    return out


# ------------------------------------------------------------------ search


async def mask_search_hits(org: str, hits: Sequence[_SearchHit]) -> None:
    """Mask each hit of a search page in place, under the namespace that stores it."""
    walk = await _page(org, [(_hit_at(h), h) for h in hits])
    if walk is None:
        return
    for h in hits:
        item = walk.at(_hit_at(h))
        if item is not None:
            _mask_hit(h, item)
        walk.apply(h, item, skip=("content", "span"))
    _record(walk.counts, "search")


def _hit_at(h: _SearchHit) -> Item:
    return h._stored_at or (h.namespace, h.source_uri)


def _mask_hit(h: _SearchHit, item: ItemMasking) -> None:
    """A hit's content, a chunk of its item's text, and the span it holds, with their
    offsets. Where the chunk sits in the item's masked text depends on the text before
    it, so a hit whose item may be masked serves no `text_range`."""
    content = item.masked(h.content, cut=Cut.BOTH)
    if h.span:
        if h.content[h.span_start : h.span_end] == h.span:
            start, end = content.at(h.span_start), content.at(h.span_end, end=True)
            h.span, h.span_start, h.span_end = content.text[start:end], start, end
        else:  # its cuts are the content's, counted there
            h.span = item.masked(h.span, cut=Cut.BOTH, counted=False).text
            at = content.text.find(h.span)
            h.span_start, h.span_end = (at, at + len(h.span)) if at >= 0 else (0, 0)
    h.content = content.text
    if item.terms:
        h.text_range = None
    if h.discussion is not None and content.cuts:
        h.discussion = _moved_turns(h.discussion, content)


# ------------------------------------------------------------------ fetch


async def mask_document(org: str, out: KnowledgeGetOutput, stored: Item) -> None:
    """Mask a fetch's answer in place, `stored` naming where its item is stored (for an
    address that holds no document, the address read: its drafts are served). Called
    before the page is cut, so the page and its offsets come from the masked text. A hash
    of a text masking changed would confirm a guessed value, so it is dropped: the
    answer's `content_sha256`, and that of every draft of an item that holds a value
    under a hidden field, since one draft may be served with its text and without it."""
    walk = await _page(org, [(stored, out)])
    if walk is None:
        return
    item = walk.at(stored)
    if item is not None:
        _mask_fetched(out, item)
    walk.apply(out, item, skip=("content", "title", "facets", "facet_explain"))
    if out.your_draft is not None:
        out.your_draft = _unhashed(walk, item, out.your_draft)
    if out.draft is not None:
        out.draft = _unhashed(walk, item, out.draft)
    if out.drafts:
        out.drafts = [_unhashed(walk, item, d) for d in out.drafts]
    _record(walk.counts, "fetch")


async def mask_graph(org: str, out: KnowledgeGetOutput) -> None:
    """Mask the graph of an answer of several documents, whose items are masked as each is
    read: each node by its own item, and each edge once, by the items it records
    (`GraphEdge._masked_under`: its two ends, every other item its link found at the
    address of either end and every item that asserts its link) joined (`_Walk.joined`),
    but a derived link's `projected` by the item stored where it was read from
    (`_Walk.values_of`). The values of the nodes' and the edges' items come from one
    read."""
    graph = out.graph
    if graph is None:
        return
    walk = await _page(
        org,
        [(at, n) for n in graph.nodes if (at := _named(n)) is not None],
        placed=[
            at
            for e in graph.edges
            for at in (*e._masked_under, e._projected_from)
            if at is not None
        ],
    )
    if walk is None:
        return
    out.graph = graph.model_copy(
        update={
            "nodes": [walk.value(n, None, text=False) for n in graph.nodes],
            "edges": [walk.value(e, None, text=False) for e in graph.edges],
        }
    )
    _record(walk.counts, "fetch")


def mask_entity(
    entity: EntityOut, hidden: Mapping[str, str], columns: CatalogueColumns | None
) -> None:
    """Mask `entity`, a record held in a namespace that hides the names `hidden` from the
    caller, in place, as a live row is masked (`_masked_row`): an attribute read under a
    hidden name, its own or the column of `columns` its catalogue fills it from, reads
    MASKED, the names read [MASKED] when a names column is hidden, the joined records
    [MASKED] when the key column is, since each address holds its record's key, and each
    other name and attribute is masked by the values those hold. A catalogue's record with
    no `columns`, whose live source declares the catalogue no more, cannot tell which
    column filled each, so all of them read masked, counted under the first hidden class.
    Its own address, key and live call name the address the caller sent, so they stay.
    With no name hidden it is left whole."""
    if not hidden:
        return
    unknown = columns is None and catalogue_of(entity.origin) is not None
    first = min(hidden.values())

    def class_of(*names: str) -> str | None:
        """The class of the first of `names` hidden: `first` when the columns are unknown."""
        return first if unknown else next((hidden[n] for n in names if n in hidden), None)

    read_from = columns.attributes if columns is not None else {}
    name_columns = columns.names if columns is not None else ()
    key_column = (columns.key,) if columns is not None else ()
    classes = {
        a: cls for a in entity.attributes if (cls := class_of(a, read_from.get(a, a))) is not None
    }
    # The class the names and the joined records each read masked under; None leaves them.
    named = class_of(*name_columns) if entity.names else None
    keyed = class_of(*key_column) if entity.joined else None
    values = [(cls, entity.attributes[a]) for a, cls in classes.items()]
    if named is not None:
        values += [(named, n) for n in entity.names]
    counts: Counter[str] = Counter(classes.values())
    counts.update(cls for cls in (named, keyed) if cls is not None)
    terms = Terms.of((cls, t) for cls, v in values for t in text_terms("keyword", v))
    item = ItemMasking(hidden, terms, frozenset(cls for cls, _ in values), counts)
    entity.attributes = {
        a: MASKED if a in classes else item.text(v) for a, v in entity.attributes.items()
    }
    entity.names = [MASKED] if named is not None else [item.text(n) for n in entity.names]
    if keyed is not None:
        entity.joined = [MASKED]
    _record(counts, "fetch")


async def mask_decision(org: str, out: KnowledgeDraftDecideOutput) -> None:
    """Mask a draft decision's answer in place under the draft's own address, as a fetch
    of that address serves the draft (a fetch that answers a mirrored copy serves none):
    its title and notes, and its hash as a fetch drops a draft's (`mask_document`). The
    decision is stored, so a masking that cannot be read masks them whole."""
    stored = (out.draft.namespace, out.draft.source_uri)
    walk = await _written_page(org, [(stored, out)])
    if walk is None:
        return
    item = walk.at(stored)
    walk.apply(out, item)
    out.draft = _unhashed(walk, item, out.draft)
    _record(walk.counts, "draft")


def _unhashed(walk: _Walk, item: ItemMasking | None, d: DraftOut) -> DraftOut:
    """`d` with an empty `content_sha256` when its item holds a value under a hidden
    field; a copy, as a cache may share it."""
    named = walk.item_of(d, item)
    return d.model_copy(update={"content_sha256": ""}) if named is not None and named.terms else d


def _mask_fetched(out: KnowledgeGetOutput, item: ItemMasking) -> None:
    """The fetch's fields whose offsets or hash follow its text: the served text and
    `content`, the passages and turns placed in it, the title, the facet cells and their
    explanations."""
    served = out._served
    body = served.text if served is not None else out.content
    whole = item.masked(body) if body is not None else None  # counted once, as `content`
    if served is not None and whole is not None:
        out._served = dataclasses.replace(
            served,
            text=whole.text,
            passages=tuple(
                dataclasses.replace(p, start=whole.at(p.start), end=whole.at(p.end, end=True))
                for p in served.passages
            ),
        )
    if out.content is not None and whole is not None:
        out.content = (
            whole.text if out.content == body else item.masked(out.content, counted=False).text
        )
    if whole is not None and whole.cuts:
        out.body_total, out.line_count = len(whole.text), doc_lines.line_count(whole.text)
        out.hidden_passages = [
            h.model_copy(update={"start": whole.at(h.start), "end": whole.at(h.end, end=True)})
            for h in out.hidden_passages
        ]
        if out.discussion is not None:
            out.discussion = _moved_turns(out.discussion, whole)
    title = item.masked(out.title) if out.title is not None else None
    if title is not None:
        out.title = title.text
    if (title is not None and title.cuts) or (whole is not None and whole.cuts):
        out.content_sha256 = None
    if out.facets is not None:
        out.facets = {
            f: [MASKED] if item.cell(f) else [item.text(v) for v in vs]
            for f, vs in out.facets.items()
        }
    if out.facet_explain is not None:
        # A text span indexes the stored text, which is the served one with no passage
        # left out.
        text = whole if whole is not None and not (whole.cuts and out._hidden_cuts) else None
        out.facet_explain = [_explained(e, item, title, text) for e in out.facet_explain]


def _explained(
    e: KnowledgeFacetExplain,
    item: ItemMasking,
    title: MaskedText | None,
    text: MaskedText | None,
) -> KnowledgeFacetExplain:
    """`e` masked: a hidden field's entry holds no value, span or excerpt, counted as the
    field's cell in `facets`; another's span moves with the masked text it indexes, and is
    dropped when no text this answer masks is known to hold it. The block's `author` is
    masked as text in either."""
    author = item.opt(e.author)
    if e.field in item.hidden:
        return e.model_copy(
            update={"value": MASKED, "span": None, "excerpt": None, "author": author}
        )
    within = title if e.input == INPUT_TITLE else text if e.input == INPUT_TEXT else None
    span = e.span
    if span is not None and within is not None:
        span = (within.at(span[0]), within.at(span[1], end=True))
    elif span is not None and item.terms:
        span = None
    return e.model_copy(
        update={
            "value": item.text(e.value),
            "excerpt": item.opt(e.excerpt, cut=Cut.BOTH),
            "span": span,
            "author": author,
        }
    )


# ------------------------------------------------------------------ list, grep, outline


async def mask_answers(org: str, answers: Sequence[tuple[Item, BaseModel]], surface: str) -> None:
    """Mask each answer in place under the item it serves, (storage namespace, address),
    and each model nested in it under the item that model names, an edge under the items
    it records (`_Walk.item_of`)."""
    _mask_each(await _page(org, answers), answers, surface)


async def mask_written(org: str, answers: Sequence[tuple[Item, BaseModel]], surface: str) -> None:
    """`mask_answers` for the answer of a write that is stored, which a refusal would say
    failed: a masking that cannot be read masks every text of the answers whole."""
    _mask_each(await _written_page(org, answers), answers, surface)


def _mask_each(walk: _Walk | None, answers: Sequence[tuple[Item, BaseModel]], surface: str) -> None:
    if walk is None:
        return
    for key, m in answers:
        walk.apply(m, walk.at(key))
    _record(walk.counts, surface)


async def masked_attributes(
    org: str, links: Sequence[tuple[Sequence[Item], Mapping[str, str]]]
) -> list[Mapping[str, str]]:
    """Each link's attributes as an edge serves them: masked once under the maskings of
    the items stored at its keys joined, as an edge is under the items it records
    (`GraphEdge._masked_under`), in one values read, for a filter that matches only what
    the reader is served. A link that hides nothing keeps its attributes. Nothing is
    served, so nothing is counted; a masking that cannot be read raises
    `FieldClassesUnavailable`."""
    walk = await _page(org, [], placed=[key for keys, _ in links for key in keys])
    if walk is None:
        return [attributes for _, attributes in links]
    return [
        walk.value(dict(attributes), walk.joined(keys), text=True) for keys, attributes in links
    ]


async def mask_list_rows(org: str, rows: Sequence[_KnowledgeListEntry]) -> None:
    """Mask each row of a list in place, under the namespace that stores it."""
    await mask_answers(org, [(_row_at(r), r) for r in rows], "list")


async def mask_list(org: str, out: KnowledgeListOutput) -> None:
    """Mask a list's page in place, in one read: its rows (`mask_list_rows`), and its
    `drafts` each under the draft's own address, as a fetch of that address serves the
    draft, with its hash dropped as a fetch drops it (`mask_document`)."""
    rows = [(_row_at(r), r) for r in out.rows]
    drafts = [((d.namespace, d.source_uri), d) for d in out.drafts]
    walk = await _page(org, [*rows, *drafts])
    if walk is None:
        return
    for key, r in rows:
        walk.apply(r, walk.at(key))
    out.drafts = [_unhashed(walk, None, walk.value(d, None, text=False)) for d in out.drafts]
    _record(walk.counts, "list")


def _row_at(r: _KnowledgeListEntry) -> Item:
    stored = r._receipt
    return (
        (stored.namespace, stored.source_uri) if stored is not None else (r.namespace, r.source_uri)
    )


async def mask_grep_lines(org: str, lines: Sequence[GrepLine]) -> None:
    """Mask each line a grep page serves, and its context, in place."""
    walk = await _page(org, [((line.namespace, line.source_uri), line) for line in lines])
    if walk is None:
        return
    for line in lines:
        item = walk.at((line.namespace, line.source_uri))
        if item is not None:
            line.text = _grep_text(item, line.text)
            line.context_before = [_grep_text(item, t) for t in line.context_before]
            line.context_after = [_grep_text(item, t) for t in line.context_after]
        walk.apply(line, item, skip=("text", "context_before", "context_after"))
    _record(walk.counts, "grep")


def _grep_text(item: ItemMasking, line: str) -> str:
    """A grep line masked. A line longer than LINE_CHARS_MAX is served cut around its
    match, with CUT on each side it was cut on (`grep_match`), where a value may be cut in
    two: that side masks the fragment the text past CUT begins or ends with. A line whose
    own text starts or ends with CUT reads as cut there, which masks no less."""
    if len(line) <= LINE_CHARS_MAX:
        return item.text(line)
    cut, start, end = Cut.NONE, 0, len(line)
    if line.startswith(CUT):
        cut, start = cut | Cut.START, len(CUT)
    if line.endswith(CUT) and end - len(CUT) >= start:
        cut, end = cut | Cut.END, end - len(CUT)
    return line[:start] + item.text(line[start:end], cut=cut) + line[end:]


async def mask_outline(org: str, out: KnowledgeOutlineOutput, stored: Item) -> None:
    """Mask an outline in place: the title, the headings and every text its sections,
    anchors and marks serve, `stored` naming where its item is stored."""
    await mask_answers(org, [(stored, out)], "outline")


@dataclass(slots=True)
class PageMasking:
    """The masking of an answer assembled from parts, the texts built from its models among
    them, each part under the item it serves (`page_masking`)."""

    _walk: _Walk

    def model(self, key: Item, m: BaseModel, *, skip: Collection[str] = ()) -> None:
        """Mask `m`, which this read built, in place under the item stored at `key`, but for
        its fields in `skip`."""
        self._walk.apply(m, self._walk.at(key), skip=skip)

    def text(self, key: Item, text: str, *, cleaned: bool = False, composed: bool = False) -> str:
        """`text` masked under the item stored at `key`; `cleaned` for a text that spells
        headings as they are cleaned (`Terms.mask`), `composed` for a line the file hook
        composes, which can hold `data` blocks (`ItemMasking.composed`)."""
        item = self._walk.at(key)
        if item is None:
            return text
        return item.composed(text) if composed else item.text(text, cleaned=cleaned)

    def reads_whole(self, key: Item) -> bool:
        """Whether every text of the item stored at `key` reads MASKED whole: its values
        could not all be read (`Terms.whole`)."""
        item = self._walk.at(key)
        return item is not None and bool(item.terms.whole)

    def counts(self) -> Counter[str]:
        """What the masking replaced so far, by class (a copy): for an answer that counts
        only the parts it keeps (`record`'s `left_out`)."""
        return self._walk.counts.copy()

    def record(self, surface: str, *, left_out: Counter[str] | None = None) -> None:
        """Count what the masking replaced (`loom.read.masked_values`) but `left_out`, what
        it replaced in parts the answer then left out."""
        _record(self._walk.counts - left_out if left_out else self._walk.counts, surface)


async def page_masking(
    org: str, answers: Sequence[tuple[Item, BaseModel]], *, also: Iterable[Item] = ()
) -> PageMasking | None:
    """The masking of an answer assembled from `answers`, each with where its item is
    stored, and from texts of the items `also` names, in one read; None when nothing they
    serve is hidden from the caller."""
    walk = await _page(org, answers, also=also)
    return None if walk is None else PageMasking(walk)


# ------------------------------------------------------------------ raw reads


async def item_masking(org: str, stored: Item) -> ItemMasking | None:
    """The masking of the one item a raw read serves (a download), `stored` naming where
    it is stored; None when the item hides nothing from the caller. Read while the
    request's access is bound: the bytes may be sent after it is not."""
    if not (await org_classes(org)).by_namespace:
        return None
    return (await _items(org, [stored], Counter())).get(stored)


# What a read `refuse_hidden` refuses says to do instead, unless its op names another way.
_MASKING_READS: Final = (
    "read its items with knowledge.search, knowledge.get or knowledge.list, which mask the values"
)
# The second way out each `field_class_not_granted` refusal names. A request reads a class
# only where each of its parties does, and the refusal does not say which one lacks it.
_GRANT_STEP: Final = (
    "ask an admin of the namespace to add the class to the grant that lacks it: yours, that "
    "of a bot or trusted caller the request runs through, or that of the audience it reads for"
)


def _refused(unverified: bool, message: str, **extra: Any) -> LoomServerError:
    """What a read that masks nothing answers where a class is hidden: 403
    `field_class_not_granted` in `message`'s words, or `FieldClassesUnavailable` where
    a role the class rests on could not be read (`Masking.unverified`): the request
    may read the class, so the call can be sent again."""
    if unverified:
        return FieldClassesUnavailable()
    return AuthInsufficientError(message, reason="field_class_not_granted", **extra)


async def refuse_hidden(
    org: str, namespaces: Iterable[str], op: str, *, instead: str = _MASKING_READS
) -> None:
    """403 `field_class_not_granted` or, where a role the class rests on could not be
    read, 503 `field_classes_unavailable` (`_refused`), for a read of `op` that serves the
    text of many items of `namespaces` and masks none of it, when a field class is hidden
    from the request in any of them; `instead` says what the caller may do. A class hidden
    with every role read decides first. Called once the gate admitted the caller to each,
    or for a namespace an export shows its caller that declares no class (the personal
    collection of an exported user), so it tells nothing of a namespace the caller does
    not read."""
    with keeping_unverified():
        masking = await masking_for(org, namespaces)
    hidden = sorted(
        (ns in masking.unverified, ns, cls)
        for ns, names in masking.hidden.items()
        for cls in names.values()
    )
    if hidden:
        unverified, ns, cls = hidden[0]
        raise _refused(
            unverified,
            f"{op} does not mask field values, and namespace {quoted_name(ns)} has a field "
            f"of the class {quoted_name(cls)}, which this request does not read there; "
            f"{instead}, or {_GRANT_STEP}.",
        )


def refuse_hidden_filters(masking: Masking, filters: Iterable[FacetPredicate]) -> None:
    """403 `field_class_not_granted` or, where a role the class rests on could not be
    read, 503 `field_classes_unavailable` (`_refused`), for the first field (sorted) of
    `filters`, the facet predicates a read keeps items by, that `masking` hides in a
    namespace and that a predicate compares values of: the items it keeps would confirm a
    value the caller does not see. A field hidden with every role read decides first. A
    test of whether an item holds a value is served, as a `count` of the field is, and so
    is counting the field, as MASKED. The 403 names a field and a class the caller sees in
    the namespace's facet rules, and a namespace it reads, so it confirms no value."""
    compared = {f.field for f in filters if f.by_value}
    found = sorted(
        (ns in masking.unverified, field, ns, cls)
        for ns, names in masking.hidden.items()
        for field, cls in names.items()
        if field in compared
    )
    if found:
        unverified, field, ns, cls = found[0]
        raise _refused(
            unverified,
            f"facet field {quoted_name(field)} carries the class {quoted_name(cls)}, which "
            f"this request does not read in namespace {quoted_name(ns)}, so it cannot be "
            f"filtered on; drop the filter, or {_GRANT_STEP}.",
            field=field,
        )


def record_aggregate(masking: Masking, fields: Iterable[str]) -> None:
    """Count each of `fields` that an aggregate statement grouped or measured and that
    `masking` hides, once per statement under each class it is hidden by
    (`loom.read.masked_values`, surface `aggregate`)."""
    wanted = set(fields)
    hidden = {(f, cls) for names in masking.hidden.values() for f, cls in names.items()}
    _record(Counter(cls for f, cls in hidden if f in wanted), "aggregate")


async def refuse_classed_items(org: str, items: Iterable[Item], op: str) -> None:
    """403 `field_class_not_granted` or, where a role the class rests on could not be
    read, 503 `field_classes_unavailable` (`_refused`), for a read of `op` that computes
    over `items`, when one of them holds a value of a field class the caller does not
    read: a value computed across items cannot be masked by the values of any one of
    them. A class hidden with every role read decides first."""
    found = await _items(org, items, Counter())
    classes = sorted({(m.unverified, c) for m in found.values() for c in m.value_classes})
    if classes:
        unverified, cls = classes[0]
        raise _refused(
            unverified,
            f"{op} reads items that hold values of the field class {quoted_name(cls)}, "
            "which this request does not read in the namespace, and cannot mask them; read "
            f"the items with knowledge.get, which masks them, or {_GRANT_STEP}.",
        )


def original_refused(item: ItemMasking) -> LoomServerError:
    """403 `field_class_not_granted` or, where a role the class rests on could not be
    read, 503 `field_classes_unavailable` (`_refused`), for an original file whose item
    holds a value of a class the caller does not read: its bytes cannot be masked."""
    return _refused(
        item.unverified,
        f'the original file holds values of the field class "{min(item.value_classes)}", which '
        "this request does not read in the namespace; read its text with knowledge.get, "
        f"which masks them, or {_GRANT_STEP}.",
    )


async def mask_texts(
    org: str,
    rows: Sequence[tuple[Item, Sequence[str]]],
    surface: str,
    *,
    cut: Cut = Cut.NONE,
    cleaned: bool = False,
) -> list[list[str]]:
    """Each row's texts masked under the item it names, as new lists, `cut` naming the
    sides each was cut out of a longer text on and `cleaned` that each spells headings
    as they are cleaned (`Terms.mask`): for an answer a process keeps unmasked and masks
    on every serve, and for the text a model reads."""
    flat = [(key, t) for key, texts in rows for t in texts]
    masked = iter(await masked_texts(org, flat, surface, cut=cut, cleaned=cleaned))
    return [[next(masked).text for _ in texts] for _, texts in rows]


async def masked_texts(
    org: str,
    texts: Sequence[tuple[Item, str]],
    surface: str,
    *,
    cut: Cut = Cut.NONE,
    cleaned: bool = False,
    written: bool = False,
    cut_from: Sequence[Sequence[CutFrom]] | None = None,
) -> list[MaskedText]:
    """Each text masked under the item it names, with the ranges the masking replaced, so
    an offset into a text moves into its masked one (`MaskedText.at`); `cut` and
    `cleaned` as `mask_texts` takes them. `written` for texts a write that is stored
    answers with: a masking that cannot be read masks each whole (`mask_written`).
    `cut_from` for passages of compared text, one entry per text: each text is cut on
    both sides, and its word edges are also read in the stored words its entry names
    (`ItemMasking.as_cut`), whatever `cut` and `cleaned` say."""
    if not texts:
        return []
    counts: Counter[str] = Counter()
    try:
        if not (await org_classes(org)).by_namespace:
            return [MaskedText(t) for _, t in texts]
        walk = _Walk(await _items(org, (key for key, _ in texts), counts), counts)
    except FieldClassesUnavailable as e:
        if not written:
            raise
        walk = _unread(e)
    out = []
    for n, (key, t) in enumerate(texts):
        item = walk.at(key)
        if item is None:
            out.append(MaskedText(t))
        elif cut_from is None:
            out.append(item.masked(t, cut=cut, cleaned=cleaned))
        else:
            out.append(item.as_cut(t, cut_from[n]))
    _record(walk.counts, surface)
    return out


async def mask_cited_chunks(org: str, chunks: Sequence[_CitedChunk]) -> None:
    """Mask each chunk a synthesis cites in place, under the item that stores it: its
    locator and its discussion's names. Its text reached the model masked
    (`mask_texts`)."""
    keyed = [((c._cited.namespace, c._cited.source_uri), c) for c in chunks if c._cited is not None]
    await mask_answers(org, keyed, "synthesize")


# ------------------------------------------------------------------ live


async def mask_live_results(found: Sequence[tuple[str, LegResult]]) -> list[LegResult]:
    """Each (registration org, leg result) with its rows masked: a cell under a name hidden
    in the registration's namespace, at any depth up to the JSON bound, reads MASKED, and
    each other string of the row is masked by the row's own hidden values (a live row has
    no stored facets). Masked on every serve, so a cached result stays unmasked. The
    masking is read once for each registration namespace, however many legs it has."""
    scopes = sorted(
        {(org, r.namespace) for org, r in found if r.table is not None and r.table.rows}
    )
    with keeping_unverified():
        maskings = await asyncio.gather(*(masking_for(org, [ns]) for org, ns in scopes))
    hidden = {(org, ns): m.names(ns) for (org, ns), m in zip(scopes, maskings, strict=True)}
    counts: Counter[str] = Counter()
    out = []
    for org, r in found:
        table = r.table
        if table is not None and table.rows and (names := hidden[(org, r.namespace)]):
            r = dataclasses.replace(r, table=_masked_table(table, names, counts))
        out.append(r)
    _record(counts, "live")
    return out


async def mask_handle_rows(
    org: str,
    columns: Sequence[tuple[str, str]],
    rows: Sequence[Sequence[JsonValue]],
    filed: Sequence[str],
) -> tuple[tuple[JsonValue, ...], ...] | None:
    """A page of a stored live result's `rows`, each under the registration namespace it is
    filed under (`filed`), masked as `mask_live_results` masks a leg's, again on every
    read: the call that stored them masked them for the classes the caller held then, and
    a class revoked since is honoured here. None when no row's namespace hides a name from
    the caller."""
    masking = await masking_for(org, set(filed))
    if masking.empty():
        return None
    hidden = {ns: names for ns in set(filed) if (names := masking.names(ns))}
    classes = {ns: [names.get(name) for name, _ in columns] for ns, names in hidden.items()}
    counts: Counter[str] = Counter()
    out = tuple(
        _masked_row(row, classes[ns], hidden[ns], counts) if ns in hidden else tuple(row)
        for ns, row in zip(filed, rows, strict=True)
    )
    _record(counts, "live")
    return out


def _masked_table(
    table: ResultTable, hidden: Mapping[str, str], counts: Counter[str]
) -> ResultTable:
    classes = [hidden.get(name) for name, _ in table.columns]
    rows = tuple(_masked_row(row, classes, hidden, counts) for row in table.rows)
    return dataclasses.replace(
        table,
        rows=rows,
        sizes=tuple(len(row_text(r)) for r in rows),
        rows_sha256=rows_sha256(rows),
    )


def _masked_row(
    row: Sequence[JsonValue],
    classes: Sequence[str | None],
    hidden: Mapping[str, str],
    counts: Counter[str],
) -> tuple[JsonValue, ...]:
    """One live row masked: a cell under a hidden column (`classes`, by position) reads
    MASKED, or [MASKED] for a list (`_masked_cell`), and each other string is masked by the
    row's own hidden values."""
    values: list[tuple[str, str]] = []
    for cls, cell in zip(classes, row, strict=True):
        _hidden_values(cell, hidden, cls, values, 0)
    terms = Terms.of((c, s) for c, v in values for s in text_terms("keyword", v))
    item = ItemMasking(hidden, terms, frozenset(c for c, _ in values), counts)
    walk = _Walk({}, counts)
    masked: list[JsonValue] = []
    for cls, cell in zip(classes, row, strict=True):
        if cls is not None:
            counts[cls] += 1
            masked.append(_masked_cell(cell))
        else:
            masked.append(walk.value(cell, item, text=True))
    return tuple(masked)


def _hidden_values(
    value: Any, hidden: Mapping[str, str], cls: str | None, out: list[tuple[str, str]], depth: int
) -> None:
    """Into `out`, (class, text) of each scalar under a hidden name in `value`; `cls` is
    the class of the name `value` itself is under, None for none. A container past the
    JSON bound is replaced whole by the walk, so nothing under it is read here either."""
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, dict | list):
        if _too_deep(depth):
            return
        if isinstance(value, dict):
            for k, v in value.items():
                _hidden_values(v, hidden, cls or hidden.get(str(k)), out, depth + 1)
        else:
            for v in value:
                _hidden_values(v, hidden, cls, out, depth + 1)
    elif cls is not None:
        out.append((cls, str(value)))
