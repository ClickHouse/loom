"""Facets: typed field values a source profile's facet rules read of a stored item
(docs/architecture/links.md#facets).

A facet rule names a field, a value type and how its raw text is found: a metadata path
(`field`), a label map (`label_map`), the longest-prefix map of a path (`path_map`), the
first line under a heading of the item's template generation (`template`), bracketed tags
in the title (`title_tag`), headings or their lines (`section`), other facets of the item
(`derived`), a pattern's capture (`capture`), a key of a machine block (`block`), the
signature of a stack trace (`stack_signature`), or the name a dataset gives another
facet's code (`dictionary`). Every raw value is parsed to its type and
stored in its canonical text; one that does not parse is dropped and counted under its
rule, never stored as text. The first rule that yields a value wins its field, so a later
rule of the same field is a fall-through. Rules are data: this module holds no label,
heading or taxonomy of its own. A dictionary rule reads a dataset, so it runs in a
second phase (`dictionary_inputs`, then `apply_dictionaries`) once the names are read.

`facet_diff` replaces an item's live facet rows by the wanted ones, so an unchanged item
writes nothing at any revision. Pure: no I/O; the patterns come compiled.
"""

from __future__ import annotations

import math
import re
import string
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, NamedTuple, get_args

from pydantic import Field, model_validator

from server.core.field_classes import CLASS_PATTERN
from server.core.hashing import canonical_json, sha256_text
from server.core.input_bounds import ClosedModel
from server.knowledge.domain.addresses import (
    ENTITY_SCHEME,
    PERSON_KIND,
    canonical,
    holds_contact,
    person_address,
)
from server.knowledge.domain.item_links import EPOCH, ItemRef, Writer, passing
from server.knowledge.domain.reference_rules import inside
from server.knowledge.domain.section_split import Section, closes_fence, fence_marker

if TYPE_CHECKING:
    from server.knowledge.domain.machine_blocks import BlockOutcome

FacetType = Literal[
    "keyword", "enum", "number", "version", "datetime", "duration", "boolean", "person", "address"
]
# The value types, in the order of the stored Enum8.
VALUE_TYPES: Final[tuple[str, ...]] = get_args(FacetType)
# A person's address: a namespace may deny counting and grouping by a field of this type.
PERSON_TYPE: Final[FacetType] = "person"
FIELD_PATTERN: Final = r"^[a-z][a-z0-9_]{0,63}$"
RULE_ID_PATTERN: Final = r"^[a-z0-9][a-z0-9_-]{0,63}$"
# A block or strip rule's id, at most 58 characters so a trust entry's `rule` names a
# block as `block:<id>`.
BLOCK_RULE_ID_PATTERN: Final = r"^[a-z][a-z0-9_-]{0,57}$"
# A dotted path into the stored metadata.
PATH_PATTERN: Final = r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$"
VALUE_CHARS_MAX: Final = 256  # not a setting: a facet value is a label, not text
MAP_ENTRIES_MAX: Final = 512  # not a setting: one rule's map, about 100 KB of profile JSON
GENERATIONS_MAX: Final = 8  # not a setting: the template generations one rule declares
ENUM_VALUES_MAX: Final = 256  # not a setting: an enum's declared values
TAG_CHARS_MAX: Final = 64  # not a setting: a title tag's text
PATTERN_CHARS_MAX: Final = 512  # not a setting: a capture or section pattern
# The rule kinds this build reads; a stored rule of another kind is a later build's.
RULE_KINDS: Final = (
    "field",
    "label_map",
    "path_map",
    "template",
    "title_tag",
    "section",
    "derived",
    "capture",
    "block",
    "stack_signature",
    "dictionary",
)
# Why a raw value was not stored, counted as `<rule id>:<reason>`.
DROP_REASONS: Final = (
    "empty",
    "too_long",
    "enum_unknown",
    "type_invalid",
    "out_of_range",
    "contact_dropped",
    "multi",
    "cap",
    "pattern_unloadable",
    "code_unknown",
    "dictionary_unknown",
    "dictionary_unavailable",
)
# Counted per item beside the drops: a template rule whose item matched no generation,
# a stored rule of a kind this build does not read, and a value a worker's row declares
# under a field no rule's id names.
TEMPLATE_UNMATCHED: Final = "template_unmatched"
RULE_UNKNOWN: Final = "rule_unknown"
UNDECLARED: Final = "undeclared"
# The prefix of an item's facet counts on its derivation record (`facet:<reason>`) and
# of its facet drops in a profile preview (`facet:<rule id>:<reason>`).
COUNT_PREFIX: Final = "facet:"
# The derivation record's count of the values a worker's row declares under a field no
# rule's id names.
UNDECLARED_COUNT: Final = f"{COUNT_PREFIX}{UNDECLARED}"
STACK_LINES_MAX: Final = 400  # not a setting: the lines of a stack section read
FRAME_CHARS_MAX: Final = 1_000  # not a setting: a frame's characters kept before normalising
_SIGNATURE_CHARS: Final = 16
# Where an explained value came from: a metadata path is `metadata.<path>`.
INPUT_TITLE: Final = "title"
INPUT_TEXT: Final = "text"
INPUT_DERIVED: Final = "derived"
METADATA_INPUT: Final = "metadata."
# A derived value's explain key holding the explains of the values it was computed from,
# each one read from the item: a derived input's own sources stand in its place.
EXPLAIN_SOURCES: Final = "sources"

_NUMBER: Final = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_GROUPED: Final = re.compile(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?")
_VERSION: Final = re.compile(r"v?(\d{1,9}(?:\.\d{1,9}){0,5})(?:[-+][0-9A-Za-z.-]{1,64})?")
_PART: Final = r"(?:(\d+(?:\.\d+)?)"
_DURATION: Final = re.compile(
    rf"P{_PART}W)?{_PART}D)?(?:T{_PART}H)?{_PART}M)?{_PART}S)?)?", re.IGNORECASE
)
_DURATION_UNITS: Final = (604_800, 86_400, 3_600, 60, 1)
_BOOLEANS: Final[Mapping[str, bool]] = {
    "true": True,
    "yes": True,
    "1": True,
    "false": False,
    "no": False,
    "0": False,
}
# A bracketed tag in a title: one class run, so the scan is linear.
_TAG: Final = re.compile(rf"\[([^\[\]\n]{{1,{TAG_CHARS_MAX}}})\]")
# A list marker opening a line, dropped before a line is read as a value.
_MARKER: Final = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s+")
_SPACES: Final = re.compile(r"\s+")
# A stored time's range: DateTime64(3) holds 1900 to 2299.
_YEARS: Final = range(1900, 2300)


# ---- rules ----


class PathEntry(ClosedModel):
    """One path map entry: a path that one of its texts prefixes gives `value`."""

    match: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        min_length=1, max_length=64
    )
    value: str = Field(min_length=1, max_length=VALUE_CHARS_MAX)


class MapEntry(PathEntry):
    """One label or title tag map entry: the raw texts it matches give `value`."""

    # Match each text as a prefix of the raw one, not the whole of it.
    prefix: bool = False


class FieldRule(ClosedModel):
    """The value at a dotted metadata path; a list gives one value per item."""

    kind: Literal["field"]
    path: str = Field(pattern=PATH_PATTERN)


class LabelMapRule(ClosedModel):
    """Each label of a metadata list that an entry matches gives the entry's value."""

    kind: Literal["label_map"]
    path: str = Field("labels", pattern=PATH_PATTERN)
    entries: list[MapEntry] = Field(min_length=1, max_length=MAP_ENTRIES_MAX, fail_fast=True)


class PathInput(ClosedModel):
    """The paths a path map reads: a metadata path's texts, or a section's lines."""

    source: Literal["field", "section"]
    path: str | None = Field(None, pattern=PATH_PATTERN)
    heading: str | None = Field(None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _names_its_input(self) -> PathInput:
        if self.source == "field" and self.path is None:
            raise ValueError("a field input names its path")
        if self.source == "section" and self.heading is None:
            raise ValueError("a section input names its heading")
        return self


class PathMapRule(ClosedModel):
    """Each path gives the value of the entry with its longest matching prefix: every
    entry matches as a prefix, so an entry takes no `prefix`."""

    kind: Literal["path_map"]
    input: PathInput
    entries: list[PathEntry] = Field(min_length=1, max_length=MAP_ENTRIES_MAX, fail_fast=True)


class TemplateGeneration(ClosedModel):
    """One generation of an item template: its headings, and the one holding the value."""

    id: str = Field(pattern=RULE_ID_PATTERN)
    # Headings that all appear in an item of this generation.
    detect: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        min_length=1, max_length=32
    )
    # The heading whose first non-empty line is the value.
    heading: str = Field(min_length=1, max_length=128)


class TemplateRule(ClosedModel):
    """The first generation whose headings all appear decides where the value is."""

    kind: Literal["template"]
    generations: list[TemplateGeneration] = Field(min_length=1, max_length=GENERATIONS_MAX)


class TitleTagRule(ClosedModel):
    """Bracketed tags in the title, mapped by the entries or kept as written."""

    kind: Literal["title_tag"]
    entries: list[MapEntry] | None = Field(None, max_length=MAP_ENTRIES_MAX, fail_fast=True)
    # With entries: a tag no entry maps is kept as written.
    keep_unmapped: bool = False


class SectionRule(ClosedModel):
    """The listed headings that appear (`heading`), or the lines under them (`lines`),
    each through `pattern` when one is set."""

    kind: Literal["section"]
    take: Literal["heading", "lines"]
    headings: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        min_length=1, max_length=64
    )
    # RE2 over each line: group `value`, else group 1, else the whole match.
    pattern: str | None = Field(None, min_length=1, max_length=PATTERN_CHARS_MAX)


class DerivedRule(ClosedModel):
    """A value from facets of the same item that other rules set: `duration` is the
    seconds from the first datetime input to the second, `first_of` the values of the
    first input that has any."""

    kind: Literal["derived"]
    op: Literal["duration", "first_of"]
    inputs: list[Annotated[str, Field(pattern=FIELD_PATTERN)]] = Field(min_length=1, max_length=8)


class CaptureRule(ClosedModel):
    """A pattern's matches in the title or the text: group `value`, else group 1, else
    the whole match. Matches in the text's code, fenced or inline, are not read, nor
    those past the point where the code scan stopped at its bound (`code_unknown`)."""

    kind: Literal["capture"]
    pattern: str = Field(min_length=1, max_length=PATTERN_CHARS_MAX)
    input: Literal["text", "title"] = "text"
    # Only the first match.
    first: bool = True


class BlockFacet(ClosedModel):
    """The values of one key of the item's last valid machine block of a block rule by a
    listed author (`profile.blocks`); a block by anyone else sets nothing."""

    kind: Literal["block"]
    block: str = Field(pattern=BLOCK_RULE_ID_PATTERN)
    key: str = Field(min_length=1, max_length=64)


class StackSignatureFacet(ClosedModel):
    """A fingerprint of the stack trace in a heading's section or a fenced block: its top
    `frames` frames, each without addresses, line numbers, template and call arguments,
    hashed. Two traces that differ only in those give one signature."""

    kind: Literal["stack_signature"]
    heading: str | None = Field(None, min_length=1, max_length=200)
    # The first word of the fenced block's info string.
    fence: str | None = Field(None, pattern=r"^[A-Za-z0-9_.+-]{1,32}$")
    frames: int = Field(5, ge=1, le=20)
    # RE2: only the lines it matches are frames; every line by default.
    frame_pattern: str | None = Field(None, min_length=1, max_length=PATTERN_CHARS_MAX)

    @model_validator(mode="after")
    def _one_section(self) -> StackSignatureFacet:
        if (self.heading is None) == (self.fence is None):
            raise ValueError("a stack signature reads one heading or one fence")
        return self


class DictionaryFacet(ClosedModel):
    """The name a dataset's column gives each code of another facet field: a dataset
    document in the source's own namespace, read at the snapshot its live document
    serves."""

    kind: Literal["dictionary"]
    # The facet field that holds the codes.
    input: str = Field(pattern=FIELD_PATTERN)
    source_uri: str = Field(min_length=1, max_length=2_048)
    dataset_id: str = Field(min_length=1, max_length=64)
    key_column: str = Field(min_length=1, max_length=128)
    value_column: str = Field(min_length=1, max_length=128)


Rule = Annotated[
    FieldRule
    | LabelMapRule
    | PathMapRule
    | TemplateRule
    | TitleTagRule
    | SectionRule
    | DerivedRule
    | CaptureRule
    | BlockFacet
    | StackSignatureFacet
    | DictionaryFacet,
    Field(discriminator="kind"),
]


class FacetRule(ClosedModel):
    """One facet rule: the field it sets, the type its values are parsed to, and where
    its raw values are read."""

    id: str = Field(pattern=RULE_ID_PATTERN)
    field: str = Field(pattern=FIELD_PATTERN)
    type: FacetType
    # An enum's allowed values; a raw value is matched without regard to case and stored
    # in the spelling listed here.
    values: list[Annotated[str, Field(min_length=1, max_length=VALUE_CHARS_MAX)]] | None = Field(
        None, max_length=ENUM_VALUES_MAX
    )
    # False: the first value only; the rest are dropped (`multi`).
    multi: bool = True
    rule: Rule
    # The field class whose values read `masked` to a reader of the source's namespace
    # whose access does not include it (docs/architecture/sharing.md, Field classes).
    # Left out of the rule's JSON when unset, so a rule without one digests as before.
    field_class: str | None = Field(None, pattern=CLASS_PATTERN, exclude_if=lambda v: v is None)


def parse_rule(value: Mapping[str, Any]) -> FacetRule | None:
    """A stored facet rule, or None for one whose `rule.kind` this build does not read
    (a later build's, counted `rule_unknown`). A rule of a kind it reads that does not
    validate raises pydantic's ValidationError, a ValueError."""
    inner = value.get("rule")
    if not isinstance(inner, Mapping) or inner.get("kind") not in RULE_KINDS:
        return None
    return FacetRule.model_validate(value)


def patterned(rule: FacetRule) -> str | None:
    """The RE2 pattern a rule runs, which `compiled_facets` compiles once per profile
    beside each map rule's lookup (`lookup`)."""
    r = rule.rule
    if isinstance(r, CaptureRule | SectionRule):
        return r.pattern
    if isinstance(r, StackSignatureFacet):
        return r.frame_pattern
    return None


def reads_code(rule: FacetRule) -> bool:
    """Whether the rule scans the item's text, and so needs its code spans: a capture
    over the text."""
    r = rule.rule
    return isinstance(r, CaptureRule) and r.input == INPUT_TEXT


def reads_sections(rule: FacetRule) -> bool:
    """Whether the rule reads the item's sections: a template, a section rule, a path
    map over a section's lines, or a stack signature of a heading's section."""
    r = rule.rule
    if isinstance(r, PathMapRule):
        return r.input.source == "section"
    if isinstance(r, StackSignatureFacet):
        return r.heading is not None
    return isinstance(r, TemplateRule | SectionRule)


def reads_fences(rule: FacetRule) -> bool:
    """Whether the rule reads the item's text for a fenced block: a stack signature of
    one."""
    r = rule.rule
    return isinstance(r, StackSignatureFacet) and r.fence is not None


# ---- values ----


@dataclass(frozen=True, slots=True)
class FacetInput:
    """What the rules read of a stored item: never a fetch."""

    title: str
    # '' when no rule reads it (`reads_code`, `reads_sections`, `reads_fences`)
    text: str
    metadata: Mapping[str, Any]
    # `section_split.detect_sections` of the text with `hidden` blanked
    # (`hidden_text.blank_ranges`), read once per item: hidden text opens no section.
    # Empty when no rule reads them (`reads_sections`).
    sections: Sequence[Section]
    # The hidden passages `text` keeps (a hidden slide or sheet, one a person shows to
    # agents; a derive's text leaves the others out): no value is read of them. Sorted
    # and apart. A machine block's values (`blocks`) are read apart from the text.
    hidden: Sequence[tuple[int, int]] = ()
    # The text's fenced blocks and inline code spans, sorted and apart
    # (`reference_rules.code_spans`), scanned once per item: a capture rule over the
    # text reads no match that starts in one.
    code: Sequence[tuple[int, int]] = ()
    # Where that scan stopped at its bound (`reference_rules.code_end`): no code is known
    # past it, so a capture rule over the text reads no match that starts there or later.
    code_end: int | None = None
    # Where the text joins what was either side of a passage a read leaves out
    # (`hidden_text.cut_points`), sorted: no value spans one, since a read that leaves
    # the passage out serves no value its span covers.
    joins: Sequence[int] = ()
    # Each block rule's last valid block by a listed author, by block rule id
    # (`machine_blocks.Evaluated.facet_blocks`).
    blocks: Mapping[str, BlockOutcome] = dataclass_field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class FacetValue:
    """One typed value: its canonical text, its typed column and, once a rule produced
    it, the rule and where it came from (`explain`: input, span, entry, generation,
    inputs, and a derived value's `sources`; offsets and indices, never the item's
    text)."""

    field: str
    value: str
    type: str
    number: float = 0.0
    time: datetime | None = None
    version: tuple[int, ...] = ()
    rule_id: str = ""
    explain: Mapping[str, Any] = dataclass_field(default_factory=dict, hash=False)


@dataclass(frozen=True, slots=True)
class FacetResult:
    """An item's facet values in profile order, and what was dropped: `dropped` by
    `<rule id>:<reason>`, `unmatched` by template rule id. `unread` holds the ids of the
    profile's stored rules of a kind this build does not read: their live values are a
    later build's, which a write keeps."""

    values: list[FacetValue] = dataclass_field(default_factory=list)
    dropped: Counter[str] = dataclass_field(default_factory=Counter)
    unmatched: Counter[str] = dataclass_field(default_factory=Counter)
    unread: frozenset[str] = frozenset()

    def produced(self) -> Counter[str]:
        """The values kept, by rule id."""
        return Counter(v.rule_id for v in self.values)


def _shortest(x: float) -> str:
    return format(x, ".15g")


def _number(text: str) -> float | None:
    if "," in text:
        if not _GROUPED.fullmatch(text):
            return None
        text = text.replace(",", "")
    if not _NUMBER.fullmatch(text):
        return None
    x = float(text)
    return x if math.isfinite(x) else None


def _duration(text: str) -> float | None:
    """Seconds from a number of seconds or an ISO 8601 duration (`P1DT2H`)."""
    if (x := _number(text)) is not None:
        return x
    m = _DURATION.fullmatch(text)
    if m is None or not any(m.groups()) or text.upper().endswith("T"):
        return None
    return sum(float(g) * unit for g, unit in zip(m.groups(), _DURATION_UNITS, strict=True) if g)


def _time(text: str) -> datetime | str:
    try:
        t = datetime.fromisoformat(text)
    except ValueError:
        return "type_invalid"
    try:
        t = t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)
    except OverflowError:  # an offset that takes year 1 or 9999 past datetime's range
        return "out_of_range"
    if t.year not in _YEARS:
        return "out_of_range"
    return t.replace(tzinfo=None, microsecond=t.microsecond // 1000 * 1000)


def _person(text: str) -> str:
    """A person's entity address, from a principal or a person address: ValueError
    (`contact_in_clear`, or `address_invalid` for any other address)."""
    if text[: len(ENTITY_SCHEME)].lower() == ENTITY_SCHEME:
        address = canonical(text)
        if not address.startswith(f"{ENTITY_SCHEME}{PERSON_KIND}/"):
            raise ValueError("address_invalid")
        return address
    return person_address(text)


def parse(value_type: str, raw: str, values: Sequence[str] | None = None) -> FacetValue | str:
    """`raw` as a value of `value_type`, the field left '', or the reason it is
    dropped: `empty`, `too_long` (a keyword, person or address past VALUE_CHARS_MAX),
    `enum_unknown`, `type_invalid`, `out_of_range` (a negative duration, a time outside
    1900 to 2299) or `contact_dropped` (a person or address that holds a contact, plain
    or percent-encoded)."""
    text = raw.strip()
    if not text:
        return "empty"
    match value_type:
        case "keyword":
            if len(text) > VALUE_CHARS_MAX:
                return "too_long"
            return FacetValue("", text, value_type)
        case "enum":
            folded = text.casefold()
            for v in values or ():
                if v.casefold() == folded:
                    return FacetValue("", v, value_type)
            return "enum_unknown"
        case "number":
            if (x := _number(text)) is None:
                return "type_invalid"
            return FacetValue("", _shortest(x), value_type, number=x)
        case "duration":
            if (x := _duration(text)) is None or not math.isfinite(x):
                return "type_invalid"
            if x < 0:
                return "out_of_range"
            return FacetValue("", _shortest(x), value_type, number=x)
        case "version":
            if (m := _VERSION.fullmatch(text)) is None:
                return "type_invalid"
            parts = tuple(int(p) for p in m.group(1).split("."))
            return FacetValue("", text, value_type, version=parts)
        case "datetime":
            t = _time(text)
            if isinstance(t, str):
                return t
            iso = f"{t:%Y-%m-%dT%H:%M:%S}.{t.microsecond // 1000:03d}Z"
            return FacetValue("", iso, value_type, time=t)
        case "boolean":
            if (b := _BOOLEANS.get(text.casefold())) is None:
                return "type_invalid"
            return FacetValue("", "true" if b else "false", value_type, number=float(b))
        case "person" | "address":
            try:
                address = _person(text) if value_type == "person" else canonical(text)
            except ValueError as e:
                return "contact_dropped" if str(e) == "contact_in_clear" else "type_invalid"
            if holds_contact(address):  # any address but an entity's is kept as given
                return "contact_dropped"
            if len(address) > VALUE_CHARS_MAX:
                return "too_long"
            return FacetValue("", address, value_type)
    return "type_invalid"


# ---- raw readers ----

# A raw value and where it came from. Each reader yields them one at a time, so `extract`
# holds no more distinct values of a rule's than it could keep and only counts the
# others.
type _Raw = tuple[str, dict[str, Any]]


def _at(metadata: Mapping[str, Any], path: str) -> Any:
    """The value at a dotted path, the whole path tried first as one key; None when a
    part is missing."""
    if path in metadata:
        return metadata[path]
    value: Any = metadata
    for part in path.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def scalar_text(value: str | int | float | bool) -> str:
    """A scalar as the text a value type parses: a boolean as `true` or `false`, never 1,
    a number as Python writes it, a string as it is. A write reads a metadata value and a
    search a filter value through this one conversion, so the two match."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _scalar(value: Any) -> str | None:
    return scalar_text(value) if isinstance(value, str | int | float) else None


def _texts(metadata: Mapping[str, Any], path: str) -> list[str]:
    """The texts at a metadata path: a scalar's, or each scalar item of a list's; none
    for a mapping or a missing path."""
    value = _at(metadata, path)
    items = value if isinstance(value, list) else [value]
    return [t for v in items if (t := _scalar(v)) is not None]


def norm_heading(heading: str) -> str:
    """A heading as a template compares it: case and spacing ignored."""
    return _SPACES.sub(" ", heading).strip().casefold()


def _title(s: Section) -> str:
    return s.path[-1] if s.path else ""


def _overlaps(spans: Sequence[tuple[int, int]], start: int, end: int) -> bool:
    """Whether `[start, end)`, at least its first character, overlaps one of the sorted,
    disjoint `spans`: of those that start before it ends, the last ends furthest."""
    i = bisect_left(spans, (max(end, start + 1),)) - 1
    return i >= 0 and spans[i][1] > start


def _hidden(item: FacetInput, start: int, end: int) -> bool:
    """Whether the span of the item's text overlaps a passage the text hides, or spans a
    place where a passage was cut out of it (`_spans_cut`)."""
    return _overlaps(item.hidden, start, end) or _spans_cut(item, start, end)


def _spans_cut(item: FacetInput, start: int, end: int) -> bool:
    """Whether the span of the item's text spans a place where a passage was cut out of
    it (`joins`): stored, it would cover the passage, which no read that leaves it out
    serves."""
    i = bisect_right(item.joins, start)
    return i < len(item.joins) and item.joins[i] < end


def _lines(item: FacetInput, s: Section) -> Iterable[tuple[str, int, int]]:
    """Each non-empty line of the section's body without its list marker, with its span
    in the item's text; a line in a hidden passage is skipped."""
    offset = s.start
    for line in s.lines:
        begin = m.end() if (m := _MARKER.match(line)) else 0
        rest = line[begin:]
        if body := rest.strip():
            start = offset + begin + len(rest) - len(rest.lstrip())
            if not _hidden(item, start, start + len(body)):
                yield body, start, start + len(body)
        offset += len(line) + 1


def _under(item: FacetInput, headings: Iterable[str]) -> list[Section]:
    wanted = {norm_heading(h) for h in headings}
    return [s for s in item.sections if norm_heading(_title(s)) in wanted]


type PathLookup = Callable[[str], int | None]
type MapLookup = Callable[[str], list[int]]


def lookup(rule: FacetRule) -> PathLookup | MapLookup | None:
    """The lookup a map rule reads, which `compiled_facets` builds once per profile
    beside the patterns (`patterned`): a path map's `path_lookup`, a label or title tag
    map's `map_lookup`; None for a rule of another kind."""
    r = rule.rule
    if isinstance(r, PathMapRule):
        return path_lookup(r)
    if isinstance(r, LabelMapRule | TitleTagRule):
        return map_lookup(r.entries or ())
    return None


def map_lookup(entries: Sequence[MapEntry]) -> MapLookup:
    """The label or title tag map's lookup of every entry that matches a text, exactly
    or, for an entry with `prefix`, as a prefix of it, in entry order. A text costs one
    dictionary probe, and one more per distinct prefix length, rather than one test per
    match of the map."""
    exact: dict[str, set[int]] = {}
    prefixed: dict[str, set[int]] = {}
    for i, e in enumerate(entries):
        for m in e.match:
            exact.setdefault(m, set()).add(i)
            if e.prefix:
                prefixed.setdefault(m, set()).add(i)
    lengths = sorted({len(m) for m in prefixed})

    def find(text: str) -> list[int]:
        found = set(exact.get(text, ()))
        for n in lengths:
            if n > len(text):
                break
            found.update(prefixed.get(text[:n], ()))
        return sorted(found)

    return find


def path_lookup(rule: PathMapRule) -> PathLookup:
    """The path map's lookup of the entry with the longest match that prefixes a text,
    the first entry that lists it on a tie; None for none. A text costs one dictionary
    probe per distinct match length, at most 128, rather than one test per match of the
    map."""
    first: dict[str, int] = {}
    for i, e in enumerate(rule.entries):
        for m in e.match:
            first.setdefault(m, i)
    lengths = sorted({len(m) for m in first}, reverse=True)

    def find(text: str) -> int | None:
        for n in lengths:
            if n <= len(text) and (i := first.get(text[:n])) is not None:
                return i
        return None

    return find


def _group(pattern: Any, m: Any) -> tuple[int, int]:
    """The span of a match's value: group `value`, else group 1, else the whole match."""
    index = pattern.groupindex.get("value", 1 if pattern.groups else 0)
    start, end = m.span(index)
    return int(start), int(end)


def _field(item: FacetInput, rule: FieldRule) -> Iterator[_Raw]:
    where = f"{METADATA_INPUT}{rule.path}"
    for t in _texts(item.metadata, rule.path):
        yield t, {"input": where}


def _label_map(item: FacetInput, rule: LabelMapRule, find: MapLookup) -> Iterator[_Raw]:
    where = f"{METADATA_INPUT}{rule.path}"
    for label in _texts(item.metadata, rule.path):
        for i in find(label):
            yield rule.entries[i].value, {"input": where, "entry": i}


def _path_map(item: FacetInput, rule: PathMapRule, longest: PathLookup) -> Iterator[_Raw]:
    src = rule.input
    if src.source == "field":
        where = f"{METADATA_INPUT}{src.path}"
        for t in _texts(item.metadata, src.path or ""):
            if (i := longest(t.strip())) is not None:
                yield rule.entries[i].value, {"input": where, "entry": i}
        return
    for sec in _under(item, [src.heading or ""]):
        for line, s, e in _lines(item, sec):
            if (i := longest(line)) is not None:
                yield rule.entries[i].value, {"input": INPUT_TEXT, "span": [s, e], "entry": i}


def _template(item: FacetInput, rule: TemplateRule) -> list[_Raw] | None:
    present = {norm_heading(_title(s)) for s in item.sections}
    for g in rule.generations:
        if all(norm_heading(h) in present for h in g.detect):
            for sec in _under(item, [g.heading]):
                for line, s, e in _lines(item, sec):
                    return [(line, {"input": INPUT_TEXT, "generation": g.id, "span": [s, e]})]
            return []
    return None


def _title_tag(item: FacetInput, rule: TitleTagRule, find: MapLookup) -> Iterator[_Raw]:
    entries = rule.entries or ()
    for m in _TAG.finditer(item.title):
        tag = m.group(1).strip()
        if not tag:
            continue
        s = m.start(1) + m.group(1).index(tag)
        ex: dict[str, Any] = {"input": INPUT_TITLE, "span": [s, s + len(tag)]}
        mapped = find(tag)
        for i in mapped:
            yield entries[i].value, {**ex, "entry": i}
        if not mapped and (not entries or rule.keep_unmapped):
            yield tag, ex


def _heading_span(item: FacetInput, s: Section) -> list[int]:
    """The span of a section's heading text in the item's text."""
    title = s.raw_title or _title(s)
    at = item.text.rfind(title, 0, s.start) if title else -1
    return [at, at + len(title)] if at >= 0 else [s.start, s.start]


def _section(item: FacetInput, rule: SectionRule, pattern: Any) -> Iterator[_Raw]:
    if rule.take == "heading":
        listed = {norm_heading(h): h for h in rule.headings}
        for sec in item.sections:
            if (h := listed.get(norm_heading(_title(sec)))) is not None:
                span = _heading_span(item, sec)
                if not _hidden(item, *span):
                    yield h, {"input": INPUT_TEXT, "span": span}
        return
    for sec in _under(item, rule.headings):
        for line, s, e in _lines(item, sec):
            if pattern is None:
                yield line, {"input": INPUT_TEXT, "span": [s, e]}
            elif (m := pattern.search(line)) is not None:
                a, b = _group(pattern, m)
                if a >= 0:
                    yield line[a:b], {"input": INPUT_TEXT, "span": [s + a, s + b]}


def _capture(
    item: FacetInput, rule: CaptureRule, pattern: Any, dropped: Counter[str], unknown: str
) -> Iterator[_Raw]:
    """The rule's raw values; a match it does not read past the point the text's code is
    known (`code_end`) is counted in `dropped` under `unknown`."""
    in_text = rule.input == INPUT_TEXT
    text = item.text if in_text else item.title
    known = item.code_end if in_text else None  # the title holds no code
    for m in pattern.finditer(text):
        s, e = _group(pattern, m)
        if s < 0 or (in_text and (inside(item.code, s) or _hidden(item, s, e))):
            continue
        if known is not None and s >= known:
            dropped[unknown] += 1
        else:
            yield text[s:e], {"input": rule.input, "span": [s, e]}
        if rule.first:
            break


def _derived(rule: DerivedRule, by_field: Mapping[str, list[FacetValue]]) -> list[_Raw]:
    """The rule's raw values, each explained with the values it was computed from
    (`EXPLAIN_SOURCES`): the one value `first_of` copies, or the two a duration spans."""

    def ex(*used: FacetValue) -> dict[str, Any]:
        sources = [s for v in used for s in _sources(v)]
        return {"input": INPUT_DERIVED, "inputs": list(rule.inputs), EXPLAIN_SOURCES: sources}

    if rule.op == "first_of":
        for f in rule.inputs:
            if f in by_field:
                return [(v.value, ex(v)) for v in by_field[f]]
        return []
    firsts = [by_field[f][0] for f in rule.inputs[:2] if f in by_field]
    if len(firsts) < 2 or firsts[0].time is None or firsts[1].time is None:
        return []
    took = (firsts[1].time - firsts[0].time).total_seconds()
    return [(_shortest(took), ex(*firsts))]


def _sources(v: FacetValue) -> list[dict[str, Any]]:
    """The explains of what `v` was read from: its own, or a derived value's sources."""
    if v.explain.get("input") == INPUT_DERIVED:
        return [dict(s) for s in v.explain.get(EXPLAIN_SOURCES) or ()]
    return [dict(v.explain)]


def _block(item: FacetInput, rule: BlockFacet) -> list[_Raw]:
    o = item.blocks.get(rule.block)
    if o is None:  # no valid block by a listed author
        return []
    ex = {
        "input": INPUT_TEXT,
        "span": [o.start, o.end],
        "author": o.author,
        "block": f"{o.rule.id}@{o.rule.version}",
    }
    return [(raw, ex) for raw in o.values.get(rule.key.casefold(), ())]


def _fenced(text: str, info: str) -> tuple[int, list[str]] | None:
    """The body of the first fenced block whose info string's first word is `info`
    (case-folded): where it starts in `text` and its lines; None for none."""
    wanted = info.casefold()
    offset = 0
    opener, start, taken = "", 0, False
    body: list[str] = []
    for line in text.split("\n"):
        end = offset + len(line) + 1
        if opener:
            if closes_fence(line, opener):
                if taken:
                    return start, body
                opener = ""
            elif taken:
                body.append(line)
        elif fence := fence_marker(line):
            opener = fence
            words = line.strip()[len(fence) :].split(maxsplit=1)
            taken, start, body = bool(words) and words[0].casefold() == wanted, end, []
        offset = end
    return (start, body) if opener and taken else None


def _frame_lines(item: FacetInput, start: int, lines: Iterable[str]) -> list[tuple[str, int, int]]:
    """The first STACK_LINES_MAX lines of a section whose body starts at `start` that may
    be frames, each with its span in the item's text: neither blank, a fence line, in a
    passage the text hides nor a line a cut falls inside (`_hidden`)."""
    out: list[tuple[str, int, int]] = []
    offset = start
    for line in lines:
        end = offset + len(line)
        if line.strip() and not fence_marker(line) and not _hidden(item, offset, end):
            out.append((line, offset, end))
            if len(out) == STACK_LINES_MAX:
                break
        offset = end + 1
    return out


def _stack_signature(
    item: FacetInput, rule: StackSignatureFacet, pattern: Any
) -> list[_Raw] | None:
    """The signature of the rule's section's top frames, its span from the first frame
    line read to the last; None when the section is not found, holds no frame, or a
    passage was cut out between those lines (`_spans_cut`), which the span would cover.
    A line a cut falls inside is no frame (`_frame_lines`), and a cut elsewhere in the
    section leaves the value as it is: no hidden text gives it."""
    if rule.heading is not None:
        wanted = norm_heading(rule.heading)
        sec = next((s for s in item.sections if norm_heading(_title(s)) == wanted), None)
        found = (sec.start, sec.lines) if sec is not None else None
    else:
        found = _fenced(item.text, rule.fence or "")
    if found is None:
        return None
    candidates = _frame_lines(item, *found)
    if pattern is not None:
        candidates = [c for c in candidates if pattern.search(c[0])]
    read = _read_frames(candidates, rule.frames)
    if not read:
        return None
    start, end = read[0][1], read[-1][2]
    if _spans_cut(item, start, end):
        return None
    frames = [frame for frame, _, _ in read]
    return [(stack_signature(frames), {"input": INPUT_TEXT, "span": [start, end]})]


def _read_frames(lines: Iterable[tuple[str, int, int]], n: int) -> list[tuple[str, int, int]]:
    """The first `n` non-empty frames of `lines` (`_frame_lines`), each normalised
    (`normal_frame`), with the span of the line it was read from."""
    out: list[tuple[str, int, int]] = []
    for line, start, end in lines:
        if frame := normal_frame(line):
            out.append((frame, start, end))
            if len(out) == n:
                break
    return out


def stack_signature(frames: Sequence[str]) -> str:
    """The first 16 hex of the SHA-256 of the frames, one a line."""
    return sha256_text("\n".join(frames))[:_SIGNATURE_CHARS]


def _is_hex(word: str) -> bool:
    return all(c in string.hexdigits for c in word)


def _word(c: str) -> bool:
    return c.isascii() and c.isalnum()


def _without_index(s: str) -> str:
    """A frame without its leading index (`#12`, `12.`, `[12]`) and `at `."""
    lead = s[:1] if s[:1] in ("#", "[") else ""
    rest = s[len(lead) :]
    digits = len(rest) - len(rest.lstrip("0123456789"))
    after = rest[digits : digits + 1]
    if digits and (lead == "#" or (lead == "[" and after == "]") or (not lead and after == ".")):
        s = rest[digits + (after in ("]", ".")) :]
    s = s.lstrip()
    return s[3:].lstrip() if s[:3] == "at " else s


def normal_frame(line: str) -> str:
    """One frame as a signature reads it, in one left-to-right scan with no pattern:
    its first FRAME_CHARS_MAX characters, without a leading index or `at `, each balanced
    `<...>` or `(...)` removed at any depth (an unbalanced opener drops the rest), `0x`
    and hex digits as `0x_`, a hex word of 8 or more characters as `_`, `:<digits>`
    suffixes and `line <digits>` dropped, spaces collapsed."""
    s = _without_index(line[:FRAME_CHARS_MAX].strip())
    kept: list[str] = []
    depth = 0
    for c in s:
        if c in "<(":
            depth += 1
        elif depth:
            if c in ">)":
                depth -= 1
        else:
            kept.append(c)
    t = "".join(kept)
    out: list[str] = []
    i, n = 0, len(t)
    while i < n:
        c = t[i]
        if _word(c):
            j = i
            while j < n and _word(t[j]):
                j += 1
            word = t[i:j]
            if word.casefold() == "line":
                k = j
                while k < n and t[k] == " ":
                    k += 1
                m = k
                while m < n and t[m].isdigit():
                    m += 1
                if m > k and (m == n or not _word(t[m])):
                    i = m
                    continue
            if word[:2] in ("0x", "0X") and len(word) > 2 and _is_hex(word[2:]):
                out.append("0x_")
            elif len(word) >= 8 and _is_hex(word):
                out.append("_")
            else:
                out.append(word)
            i = j
        elif c == ":" and i + 1 < n and t[i + 1].isdigit():
            i += 1
            while i < n and t[i].isdigit():
                i += 1
        else:
            out.append(c)
            i += 1
    return " ".join("".join(out).split())


# ---- extraction ----


def extract(
    item: FacetInput,
    rules: Sequence[FacetRule],
    *,
    limit: int,
    compiled: Mapping[str, Any] | None = None,
) -> FacetResult:
    """The facet values `rules` give `item`, at most `limit`: the non-derived rules in
    profile order, then the derived ones (the dictionary ones are `apply_dictionaries`'),
    the first rule that yields a value winning its
    field; each raw value parsed to the rule's type, kept once, and the first only for a
    rule that is not `multi`. A value that does not parse, one past `multi`, one past
    `limit` (in profile order) and a capture's match where the text's code is not known
    are counted under their rule. A rule holds at most what it could keep, `limit`
    distinct values or its first when not `multi`: a further one is counted (`cap` or
    `multi`) each time its reader yields it and never held, and a repeat of a held value
    is no drop. `compiled` holds each capture and section rule's compiled pattern and
    each map rule's lookup (`lookup`) by rule id (`compiled_facets`): no pattern is
    compiled and no lookup built here, so a wave may run it in a worker thread."""
    found = compiled or {}
    order = {r.id: i for i, r in enumerate(rules)}
    by_field: dict[str, list[FacetValue]] = {}
    won: dict[str, int] = {}  # field -> the profile position of the rule that set it
    dropped: Counter[str] = Counter()
    unmatched: Counter[str] = Counter()
    # a dictionary rule reads a dataset: its phase is `apply_dictionaries`
    ranked = [r for r in rules if r.rule.kind not in ("derived", "dictionary")]
    ranked += [r for r in rules if r.rule.kind == "derived"]
    for r in ranked:
        if r.field in by_field:
            continue
        built = found.get(r.id)
        if built is None and patterned(r) is not None:
            dropped[f"{r.id}:pattern_unloadable"] += 1
            continue
        raw = _raw(item, r, built, by_field, dropped)
        if raw is None:
            unmatched[r.id] += 1
            continue
        # No more than the rule could keep: `limit` values, or its first when not `multi`.
        held, past = (limit, f"{r.id}:cap") if r.multi else (1, f"{r.id}:multi")
        typed: dict[str, FacetValue] = {}
        for text, ex in raw:
            v = parse(r.type, text, r.values)
            if isinstance(v, str):
                dropped[f"{r.id}:{v}"] += 1
            elif v.value in typed:
                continue  # a repeat of a held value
            elif len(typed) < held:
                typed[v.value] = replace(v, field=r.field, rule_id=r.id, explain=ex)
            else:  # not held, so a repeat of it counts again
                dropped[past] += 1
        if typed:
            by_field[r.field], won[r.field] = list(typed.values()), order[r.id]
    values: list[FacetValue] = []
    for f in sorted(by_field, key=won.__getitem__):
        for v in by_field[f]:
            if len(values) < limit:
                values.append(v)
            else:
                dropped[f"{v.rule_id}:cap"] += 1
    return FacetResult(values, dropped, unmatched)


def _raw(
    item: FacetInput,
    r: FacetRule,
    compiled: Any,
    by_field: Mapping[str, list[FacetValue]],
    dropped: Counter[str],
) -> Iterable[_Raw] | None:
    """The raw values of one rule, as its reader yields them through `compiled`, the
    rule's compiled pattern or map lookup; None for a template no generation of which
    matched. A capture's matches past the point the text's code is known are counted in
    `dropped` (`code_unknown`) as they are read."""
    match r.rule:
        case FieldRule() as rule:
            return _field(item, rule)
        case LabelMapRule() as rule:
            return _label_map(item, rule, compiled)
        case PathMapRule() as rule:
            return _path_map(item, rule, compiled)
        case TemplateRule() as rule:
            return _template(item, rule)
        case TitleTagRule() as rule:
            return _title_tag(item, rule, compiled)
        case SectionRule() as rule:
            return _section(item, rule, compiled)
        case CaptureRule() as rule:
            return _capture(item, rule, compiled, dropped, f"{r.id}:code_unknown")
        case DerivedRule() as rule:
            return _derived(rule, by_field)
        case BlockFacet() as rule:
            return _block(item, rule)
        case StackSignatureFacet() as rule:
            return _stack_signature(item, rule, compiled)
        case DictionaryFacet():
            return []


# ---- dictionaries ----


@dataclass(frozen=True, slots=True)
class Dictionary:
    """What one dictionary rule's dataset names: the snapshot read, and each code asked
    for with its name, None for a code the snapshot does not hold."""

    snapshot_id: int
    names: Mapping[str, str | None]


def dictionary_inputs(result: FacetResult, rules: Sequence[FacetRule]) -> dict[str, set[str]]:
    """Each dictionary rule's id -> the codes its input field holds in `result`."""
    return {
        r.id: {v.value for v in result.values if v.field == r.rule.input}
        for r in rules
        if isinstance(r.rule, DictionaryFacet)
    }


def apply_dictionaries(
    result: FacetResult,
    rules: Sequence[FacetRule],
    named: Mapping[str, Dictionary | None],
    *,
    limit: int,
) -> FacetResult:
    """`result` with the values each dictionary rule names, the codes' own values kept:
    a code's name parsed to the rule's type; a code the snapshot does not hold is
    counted `dictionary_unknown`, and every code of a rule whose dataset has no served
    snapshot (none in `named`) `dictionary_unavailable`. A field another rule set keeps
    its values, and the per-item `limit` holds over the whole."""
    values = list(result.values)
    dropped = Counter(result.dropped)
    fields = {v.field for v in values}
    for r in rules:
        d = r.rule
        if not isinstance(d, DictionaryFacet) or r.field in fields:
            continue
        codes = list(dict.fromkeys(v.value for v in result.values if v.field == d.input))
        if not codes:
            continue
        if (dic := named.get(r.id)) is None:
            dropped[f"{r.id}:dictionary_unavailable"] += len(codes)
            continue
        dataset = f"{d.source_uri}#{d.dataset_id}"
        typed: dict[str, FacetValue] = {}
        for code in codes:
            if (name := dic.names.get(code)) is None:
                dropped[f"{r.id}:dictionary_unknown"] += 1
                continue
            v = parse(r.type, name, r.values)
            if isinstance(v, str):
                dropped[f"{r.id}:{v}"] += 1
            elif v.value not in typed:
                ex = {
                    "input": INPUT_DERIVED,
                    "inputs": [d.input],
                    "dataset": dataset,
                    "snapshot": str(dic.snapshot_id),
                }
                typed[v.value] = replace(v, field=r.field, rule_id=r.id, explain=ex)
        kept = list(typed.values())
        if not r.multi and len(kept) > 1:
            dropped[f"{r.id}:multi"] += len(kept) - 1
            kept = kept[:1]
        for v in kept:
            if len(values) < limit:
                values.append(v)
            else:
                dropped[f"{r.id}:cap"] += 1
        if kept:
            fields.add(r.field)
    return replace(result, values=values, dropped=dropped)


# ---- the owned-set diff ----


class FacetKey(NamedTuple):
    """One facet key of an item: `document_facet_items`' key after (org, namespace,
    source_uri)."""

    field: str
    value: str


class LiveFacet(NamedTuple):
    """The newest version of one facet key of an item, a tombstone too: its columns
    after (org, namespace, source_uri), times naive UTC."""

    field: str
    value: str
    value_type: str
    value_number: float
    value_time: datetime
    value_version: tuple[int, ...]
    source_name: str
    rule_id: str
    revision: int
    explain: str
    removed: int
    removed_at: datetime
    agent: str
    user_id: str
    session_id: str
    actor: str
    source_class: str
    version: int

    @property
    def key(self) -> FacetKey:
        return FacetKey(self.field, self.value)


@dataclass(frozen=True, slots=True)
class FacetWrite:
    """A new version of one wanted value, past the live row it replaces."""

    value: FacetValue
    version: int


@dataclass(frozen=True, slots=True)
class FacetDiff:
    """What replaces an item's live facets by the wanted ones: new versions, and
    tombstones that copy the live rows."""

    inserts: tuple[FacetWrite, ...] = ()
    tombstones: tuple[LiveFacet, ...] = ()

    @property
    def writes(self) -> bool:
        return bool(self.inserts or self.tombstones)


def explain_text(explain: Mapping[str, Any]) -> str:
    """A value's `explain` as stored: canonical JSON, so equal ones compare equal."""
    return canonical_json(dict(explain))


def _payload(v: FacetValue, source_name: str, w: Writer) -> tuple[Any, ...]:
    """What makes a rewrite: the typed columns, the rule, the explain, the source and the
    writer's identity; never the revision or the version."""
    return (
        v.type,
        float(v.number),
        v.time or EPOCH,
        tuple(v.version),
        v.rule_id,
        explain_text(v.explain),
        source_name,
        w.agent,
        w.user_id,
        w.session_id,
        w.actor,
        w.source_class,
    )


def _live_payload(r: LiveFacet) -> tuple[Any, ...]:
    return (
        r.value_type,
        float(r.value_number),
        r.value_time,
        tuple(r.value_version),
        r.rule_id,
        r.explain,
        r.source_name,
        r.agent,
        r.user_id,
        r.session_id,
        r.actor,
        r.source_class,
    )


def facet_diff(
    live: Mapping[FacetKey, LiveFacet],
    wanted: Sequence[FacetValue],
    *,
    item: ItemRef,
    writer: Writer,
    rewrite: bool,
    now: datetime,
    now_ns: int,
    unread: frozenset[str] = frozenset(),
) -> FacetDiff:
    """Replace the item's live facets with `wanted`, keyed `(field, value)`: a key not
    live is inserted at `now_ns`, one live as a tombstone or with another payload at a
    version past it, an equal one writes nothing; a live key not wanted is tombstoned, its
    owner's identity kept and `writer` the remover, unless a rule of `unread` (a kind
    this build does not read) wrote it: a build never tombstones what a later build's
    rule writes. `rewrite` (the item's record is pending) rewrites every wanted key. No
    tombstone is sent again: the item-keyed table this reads is the view's target, where
    a lost tombstone still reads live."""
    inserts: list[FacetWrite] = []
    keys: set[FacetKey] = set()
    for v in wanted:
        k = FacetKey(v.field, v.value)
        if k in keys:
            continue
        keys.add(k)
        row = live.get(k)
        if row is None:
            inserts.append(FacetWrite(v, now_ns))
        elif row.removed or rewrite or _live_payload(row) != _payload(v, item.source_name, writer):
            inserts.append(FacetWrite(v, passing(now_ns, row.version)))
    tombstones = [
        row._replace(
            removed=1, removed_at=now, actor=writer.actor, version=passing(now_ns, row.version)
        )
        for k, row in live.items()
        if k not in keys and not row.removed and row.rule_id not in unread
    ]
    return FacetDiff(tuple(inserts), tuple(tombstones))
