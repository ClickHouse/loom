"""Reference rules: patterns over stored text that name other items, declared as data
(docs/architecture/links.md#reference-rules). Pure: no I/O besides reading the shipped
rule file, no settings, no logging.

A rule compiles to RE2, so a scan is linear in the text whatever the pattern, and a
construct RE2 lacks (a backreference, lookaround) is refused with its position, never
emulated. `prepare` reads one text's structure once for every rule of its item (fenced
and inline code, HTML comments, quoted lines, sections), and `match` runs one compiled
rule over it: excluded spans first, then the captures fill the address template, from
the item's container when a reference is bare, the validators accept or drop each
match, and each accepted match yields its outputs. Every candidate that is not accepted
is counted by its reason.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import sys
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Final, Literal, NamedTuple

import re2
from pydantic import Field

from server.core.caller_regex import PatternTooLargeError, compile_caller_regex
from server.core.digit_checks import luhn, mod11, mod97
from server.core.errors import ValidationError
from server.core.hashing import valid_unicode
from server.core.html_comments import OPEN, comment_close
from server.core.input_bounds import ClosedModel
from server.knowledge.domain.section_split import (
    closes_fence,
    fence_marker,
    without_closing_hashes,
)

RULE_ID: Final = r"^[a-z][a-z0-9_]{0,47}$"
FIELD_NAME: Final = r"^[a-z][a-z0-9_]{0,31}$"
KIND_NAME: Final = r"^[a-z][a-z0-9_]{0,63}$"
# None of the bounds below is a setting: a stored rule must validate, compile and match
# the same way on every replica that reads it, so each is part of what a rule means.
PATTERN_CHARS_MAX: Final = 1_000  # not a setting: a rule's pattern
TEMPLATE_CHARS_MAX: Final = 512  # not a setting: an address template
PROGRAM_SIZE_MAX: Final = 4_096  # not a setting: RE2 program size of one compiled rule
PATTERN_MEM_MAX: Final = 8 << 20  # not a setting: RE2 max_mem, its DFA cache included
EXCLUSION_SPANS_MAX: Final = 10_000  # not a setting: matches one structure scan reads in a text
# RE2 reads a match's groups in time proportional to the match times the program, so a
# longer candidate is dropped before its groups are read.
MATCH_CHARS_MAX: Final = 2_048  # not a setting: bounds the group read of one candidate
ADDRESS_CHARS_MAX: Final = 2_048  # not a setting: the stored address bound
CAPTURE_CHARS_MAX: Final = 200  # not a setting: a capture kept for counts and previews
SCAN_FLOOR: Final = 2_000  # not a setting: the fewest candidates an item's scan budget reads
SUFFIXES: Final = 9  # groups `name_1` … `name_9` fold into `name`
SAMPLE_MAX: Final = 20  # not a setting: matches kept that were not accepted, for a preview

REASONS: Final = frozenset(
    {
        "excluded_code",
        "excluded_comment",
        "excluded_quote",
        "excluded_negation",
        "excluded_pattern",
        "excluded_saturated",
        "too_long",
        "invalid",
        "out_of_range",
        "unknown_container",
        "template_invalid",
        "capped",
    }
)
# The reasons that count as a rule's drops: it matched text it could not use.
DROPS: Final = frozenset(
    {"too_long", "invalid", "out_of_range", "unknown_container", "template_invalid", "capped"}
)

# Loom's shipped rules. A rule's version names the links and digests the records every
# build derives with it, so a change to one ships with a fleet gate, or two builds of a
# roll would undo each other's links; a new rule does too, or each build would derive
# the copies of a profile naming it again at every turn, as their digests differ
# (docs/architecture/links.md#rolling-upgrade).
_DEFAULTS_FILE: Final = Path(__file__).with_name("reference_rules_defaults.json")
# The reference starts its line, after blanks or a list bullet; group 1 is the reference.
_LINE_START: Final = r"(?m:^)[ \t]*(?:[-*+][ \t]+)?("
# An empty match names nothing, and a pattern that matches empty text somewhere spends the
# item's scan budget at every such place. RE2's assertions read at most one character
# each side, so an empty match between each pair of these sides finds every pattern that
# can: the text's end, a newline, a word character and any other.
_SIDES: Final = ("", "\n", "a", " ")
_GROUP_SUFFIXES: Final = tuple(f"_{n}" for n in range(1, SUFFIXES + 1))
# Characters a negative pattern reads each side of the reference.
_NEGATIVE_REACH: Final = 200  # not a setting: part of what a rule means, as the bounds above
# The binding under the `re2` wrapper. Its `Match` answers every group's byte span in one
# call, where the wrapper adds a Python pass per group and per offset; the per-candidate
# reads (groups, negation window, negative patterns) go through it, over UTF-8 bytes.
_BINDING: Final[Any] = re2._re2.RE2
_ANCHOR_BOTH: Final = _BINDING.Anchor.ANCHOR_BOTH
_UNANCHORED: Final = _BINDING.Anchor.UNANCHORED
# The binding's offset converters, as the wrapper's searches use them: a count of
# characters to bytes of UTF-8 from a byte offset, and bytes to characters.
_CHARS_TO_BYTES: Final[Any] = re2._re2.CharLenToBytes
_BYTES_TO_CHARS: Final[Any] = re2._re2.BytesToCharLen


# ---- the rule, as data ----

TextField = Literal["title", "body"]
_TEXT_FIELDS: Final[tuple[TextField, ...]] = ("title", "body")


class AppliesTo(ClosedModel):
    kinds: list[Annotated[str, Field(pattern=KIND_NAME)]] = Field(
        default_factory=list, max_length=32
    )
    fields: list[TextField] = Field(
        default_factory=lambda: list(_TEXT_FIELDS), min_length=1, max_length=2
    )
    sections: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=32
    )
    authors: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, max_length=256
    )


class AddressSpec(ClosedModel):
    template: str = Field(min_length=1, max_length=TEMPLATE_CHARS_MAX)  # `{field}` placeholders
    context: Literal["container", "none"] = "container"
    lower: list[Annotated[str, Field(pattern=FIELD_NAME)]] = Field(
        default_factory=list, max_length=16
    )


class KnownSet(ClosedModel):
    type: Literal["known_set"]
    capture: str = Field(pattern=FIELD_NAME)
    values: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        min_length=1, max_length=1_000
    )
    case_sensitive: bool = False


class Range(ClosedModel):
    type: Literal["range"]
    capture: str = Field(pattern=FIELD_NAME)
    margin: int = Field(500, ge=0, le=10_000_000)  # over the container's highest known number
    min: int = Field(1, ge=0)


class Checksum(ClosedModel):
    type: Literal["checksum"]
    capture: str = Field(pattern=FIELD_NAME)
    algorithm: Literal["luhn", "mod97", "mod11"]


Validator = Annotated[KnownSet | Range | Checksum, Field(discriminator="type")]


class NegationWindow(ClosedModel):
    terms: list[Annotated[str, Field(min_length=1, max_length=32)]] = Field(
        min_length=1, max_length=32
    )
    window_chars: int = Field(24, ge=1, le=200)


class Exclusions(ClosedModel):
    fenced_code: bool = True  # fenced blocks and inline code spans
    html_comments: bool = True  # from "<!--" to what ends it, outside code
    quotes: bool = True  # lines starting with ">"
    negation_window: NegationWindow | None = None
    negative_patterns: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, max_length=16
    )
    line_start: bool = False  # the reference starts its line (after blanks or a bullet)


class LinkOutput(ClosedModel):
    type: Literal["link"]
    relation: str = Field(min_length=1, max_length=64)  # a relation name or alias


class MentionOutput(ClosedModel):
    type: Literal["mention"]
    entity_kind: str = Field(pattern=KIND_NAME)
    capture: str = Field(pattern=FIELD_NAME)


class KeyOutput(ClosedModel):
    type: Literal["key"]
    kind: str = Field(pattern=KIND_NAME)
    capture: str = Field(pattern=FIELD_NAME)


Output = Annotated[LinkOutput | MentionOutput | KeyOutput, Field(discriminator="type")]


class ReferenceRule(ClosedModel):
    id: str = Field(pattern=RULE_ID)
    version: int = Field(1, ge=1, le=1_000_000)
    pattern: str = Field(min_length=1, max_length=PATTERN_CHARS_MAX)
    case_sensitive: bool = True
    applies_to: AppliesTo = Field(default_factory=AppliesTo)
    address: AddressSpec
    validators: list[Validator] = Field(default_factory=list, max_length=8, fail_fast=True)
    exclusions: Exclusions = Field(default_factory=Exclusions)
    output: list[Output] = Field(min_length=1, max_length=4, fail_fast=True)


# ---- compile ----


@dataclass(frozen=True, slots=True)
class Compiled:
    rule: ReferenceRule
    regex: Any  # RE2 with the rule's groups
    finder: Any  # binding: the same pattern with no capture group, found by DFA alone
    reader: Any  # binding: `regex`, reads one candidate's groups
    ref_group: int  # the reference's group: 1 when line_start wraps the pattern, else 0
    groups: frozenset[str]  # named groups, suffixes folded
    folds: tuple[tuple[str, tuple[int, ...]], ...]  # each folded name and its group indexes
    fields: tuple[str, ...]  # template placeholders, in order
    literals: tuple[str, ...]  # the template's text around them, one more than fields
    lower: tuple[str, ...]  # template fields lower-cased before validation
    known: tuple[frozenset[str], ...]  # each validator's known values; empty for the others
    ranged: bool  # a validator checks a range
    negation: Any | None  # binding: the negation window's terms
    negative: Any | None  # binding: every negative pattern as one alternation
    digest: str  # 16 hex of sha256 over the rule's canonical JSON


def _binding(regex: Any) -> Any:
    return _BINDING(regex.pattern.encode(), regex.options)


def _found(binding: Any, data: bytes, pos: int, endpos: int) -> bool:
    return bool(binding.Match(_UNANCHORED, data, pos, endpos)[0][0] >= 0)


def _context(text: str, start: int, stop: int) -> tuple[bytes, int, int]:
    r"""`text[start:stop]` as UTF-8 with one character of context each side, and the byte
    span it holds there: a search over that span sees `^`, `$` and `\b` at its ends as
    in the whole text."""
    head = text[start - 1 : start].encode() if start else b""
    body = text[start:stop].encode()
    return head + body + text[stop : stop + 1].encode(), len(head), len(head) + len(body)


def _place(where: str, path: str) -> dict[str, str]:
    """A refusal's `field`, `where` in words, and its `path`, the refused part's JSON
    path under its rule, when it has one."""
    return {"field": where, "path": path} if path else {"field": where}


def _refused(where: str, message: str, reason: str, path: str = "") -> ValidationError:
    return ValidationError(f"{where}: {message}", reason=reason, **_place(where, path))


def compile_pattern(
    pattern: str,
    *,
    where: str,
    path: str = "",
    case_sensitive: bool = True,
    match_only: bool = False,
    advice: str = "shorten it",
) -> Any:
    r"""The RE2 program of a pattern a profile carries, or ValidationError (422) that
    names `where`, and `path` with one: `pattern_too_large` past the memory bound or past
    `PROGRAM_SIZE_MAX` instructions, with `advice`, else `pattern_invalid` with the
    fragment refused and its position in the pattern. RE2 is linear in the text for any
    program, and where its DFA outgrows the memory bound, its NFA reads up to the whole
    program at each character, so the program bound caps that cost. RE2's `\C` is refused
    too: it matches one byte of a character's UTF-8, so a match could split a character."""
    try:
        regex = compile_caller_regex(
            pattern, case_sensitive=case_sensitive, match_only=match_only, max_mem=PATTERN_MEM_MAX
        )
    except PatternTooLargeError:
        raise _refused(
            where,
            f"compiles past RE2's memory bound of {PATTERN_MEM_MAX >> 20} MiB; {advice}",
            "pattern_too_large",
            path,
        ) from None
    except ValidationError as e:
        # `refused` and `position`, where RE2 named the fragment, pass through.
        position = e.extra.get("position")
        suffix = "" if position is None else f" at position {position}"
        raise ValidationError(
            f"{where}: {e.message}{suffix}",
            reason="pattern_invalid",
            **_place(where, path),
            **e.extra,
        ) from None
    if (at := next((i for i, letter in _escapes(pattern) if letter == "C"), -1)) >= 0:
        raise ValidationError(
            f"{where}: \\C at position {at} matches one byte, which can split a character; "
            "use . to match one character",
            reason="pattern_invalid",
            **_place(where, path),
            refused="\\C",
            position=at,
        )
    if (size := regex.programsize) > PROGRAM_SIZE_MAX:
        raise _refused(
            where,
            f"compiles to {size} instructions; the most is {PROGRAM_SIZE_MAX}; {advice}",
            "pattern_too_large",
            path,
        )
    return regex


def compile(rule: ReferenceRule, *, context_fields: frozenset[str] = frozenset()) -> Compiled:
    """The rule's RE2 programs and its checked template, or ValidationError (422) with
    `reason` `pattern_invalid`, `pattern_too_large` or `template_field`, its `field` the
    part refused in words and its `path` that part's JSON path under the rule
    (`validators[1]`). `context_fields`
    are the container fields the item's address gives (owner and repository, for
    example); a bare reference takes them when its template context is `container`."""
    name = f"extractor {rule.id!r}"
    where = f"{name} pattern"
    # The rule's own pattern compiles first, so a refusal is RE2's over the caller's text;
    # the line-start wrapper then closes only its own parenthesis.
    advice = "shorten it or split it into two rules"
    plain = compile_pattern(
        rule.pattern, where=where, path="pattern", case_sensitive=rule.case_sensitive, advice=advice
    )
    line_start = rule.exclusions.line_start
    source = f"{_LINE_START}{_closed(rule.pattern)})" if line_start else rule.pattern
    regex = (
        compile_pattern(
            source, where=where, path="pattern", case_sensitive=rule.case_sensitive, advice=advice
        )
        if line_start
        else plain
    )
    index: dict[str, int] = regex.groupindex
    names = frozenset(index)
    # RE2 takes a name twice and answers for its first group only, which would lose the
    # captures of every later alternative.
    if twice := sorted(n for n in names if _openers(rule.pattern, n) > 1):
        raise _refused(
            where,
            f"group name {twice[0]} appears twice; name the alternatives "
            f"{twice[0]}_1 to {twice[0]}_{SUFFIXES}",
            "pattern_invalid",
            "pattern",
        )
    if any(plain.fullmatch(a + b, len(a), len(a)) for a in _SIDES for b in _SIDES):
        raise _refused(
            where,
            "matches empty text; a reference holds at least one character",
            "pattern_invalid",
            "pattern",
        )
    folds = tuple((stem, tuple(index[g] for g in members)) for stem, members in _folds(names))
    groups = frozenset(stem for stem, _ in folds)
    context = context_fields if rule.address.context == "container" else frozenset()
    fields, literals = _template(
        rule.address.template,
        f"{name} address template",
        groups | context,
        bool(context),
        path="address.template",
    )
    field_set = frozenset(fields)
    for lowered in rule.address.lower:
        if lowered not in field_set:
            raise _refused(
                f"{name} address lower",
                f"{{{lowered}}} is not a field of the template",
                "template_field",
                "address.lower",
            )
    # A capture reads a group or a template field: a container field the template does
    # not take is never filled.
    captures = [
        (f"{name} validator {i}", f"validators[{i}]", v.capture)
        for i, v in enumerate(rule.validators)
    ]
    captures += [
        (f"{name} output {i}", f"output[{i}]", o.capture)
        for i, o in enumerate(rule.output)
        if not isinstance(o, LinkOutput)
    ]
    for part, at, capture in captures:
        if capture not in groups and capture not in field_set:
            raise _refused(part, _unknown_capture(capture, bool(context)), "template_field", at)
    negation = None
    if (window := rule.exclusions.negation_window) is not None:
        for i, term in enumerate(window.terms):
            if not valid_unicode(term):  # `re2.escape` reads UTF-8
                raise _refused(
                    f"{name} negation window term {i}",
                    "holds a lone surrogate (half of a UTF-16 pair, which UTF-8 cannot encode)",
                    "pattern_invalid",
                    f"exclusions.negation_window.terms[{i}]",
                )
        terms = "|".join(re2.escape(term) for term in window.terms)
        negation = compile_pattern(
            rf"(?i)[^\pL\pN_](?:{terms})[^\pL\pN_]",
            where=f"{name} negation window",
            path="exclusions.negation_window",
            match_only=True,
            advice="use fewer or shorter terms",
        )
    patterns = rule.exclusions.negative_patterns
    for i, negative_pattern in enumerate(patterns):
        part, at = f"{name} negative pattern {i}", f"exclusions.negative_patterns[{i}]"
        checked = compile_pattern(
            negative_pattern,
            where=part,
            path=at,
            case_sensitive=rule.case_sensitive,
            match_only=True,
        )
        # RE2 keeps a named group capturing under `never_capture`, and placing it costs a
        # second read of each window searched.
        if checked.groupindex:
            group = min(checked.groupindex, key=checked.groupindex.__getitem__)
            raise _refused(
                part,
                f"names group {group}, which nothing fills; write it (?:...)",
                "pattern_invalid",
                at,
            )
    # One alternation, so a candidate costs one negative search whatever their number.
    negative = None
    if patterns:
        negative = compile_pattern(
            "|".join(f"(?:{_closed(p)})" for p in patterns),
            where=f"{name} negative patterns",
            path="exclusions.negative_patterns",
            case_sensitive=rule.case_sensitive,
            match_only=True,
            advice="shorten or drop one of them",
        )
    return Compiled(
        rule=rule,
        regex=regex,
        finder=_binding(_finder(source, names, rule.case_sensitive)),
        reader=_binding(regex),
        ref_group=1 if line_start else 0,
        groups=groups,
        folds=folds,
        fields=fields,
        literals=literals,
        lower=tuple(dict.fromkeys(rule.address.lower)),
        known=tuple(
            frozenset(x if v.case_sensitive else x.casefold() for x in v.values)
            if isinstance(v, KnownSet)
            else frozenset()
            for v in rule.validators
        ),
        ranged=any(isinstance(v, Range) for v in rule.validators),
        negation=_binding(negation) if negation is not None else None,
        negative=_binding(negative) if negative is not None else None,
        digest=hashlib.sha256(canonical_json(rule).encode()).hexdigest()[:16],
    )


def _escapes(pattern: str) -> Iterator[tuple[int, str]]:
    r"""Each backslash escape of `pattern`, as its position and the character after the
    backslash, skipping the text a `\Q` quotes: to its `\E`, or to the pattern's end,
    which RE2 reads as text. Called on a pattern RE2 compiled, so every `\Q` stands
    outside a class."""
    i = pattern.find("\\")
    while i >= 0:
        letter = pattern[i + 1 : i + 2]
        yield i, letter
        if letter == "Q":
            if (close := pattern.find("\\E", i + 2)) < 0:
                return
            i = pattern.find("\\", close + 2)
        else:
            i = pattern.find("\\", i + 2)


def _closed(pattern: str) -> str:
    r"""`pattern` with an `\E` after a `\Q` it leaves open: wrapped or joined to other
    text, the pattern means what it meant alone."""
    for i, letter in _escapes(pattern):
        if letter == "Q" and pattern.find("\\E", i + 2) < 0:
            return pattern + "\\E"
    return pattern


def _openers(pattern: str, name: str) -> int:
    return pattern.count(f"(?P<{name}>") + pattern.count(f"(?<{name}>")


def _folds(names: frozenset[str]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Each folded name with its groups: `name` first, then `name_1` … `name_9`, so
    alternatives that capture one field can each name a group for it."""
    stems: dict[str, list[str]] = {}
    for group in sorted(names):
        stem = group[:-2] if len(group) > 2 and group.endswith(_GROUP_SUFFIXES) else group
        stems.setdefault(stem, []).append(group)
    return tuple((stem, tuple(stems[stem])) for stem in sorted(stems))


def _unknown_field(name: str, context: bool) -> str:
    gives = "a group of the pattern or a container field" if context else "a group of the pattern"
    return f"{{{name}}} is not {gives}"


def _unknown_capture(name: str, context: bool) -> str:
    if context:
        return f"{{{name}}} is neither a group of the pattern nor a field of the template"
    return f"{{{name}}} is not a group of the pattern"


def _template(
    template: str, where: str, allowed: frozenset[str], context: bool, *, path: str = ""
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(placeholders in order, the text around them), scanned without a regex. A template
    with surrounding blanks, a control character or an unmatched brace, a placeholder
    that is no field name, or one `allowed` does not hold is refused (422
    `template_field`)."""
    if template != template.strip() or not template.isprintable():
        raise _refused(
            where, "holds surrounding blanks or a control character", "template_field", path
        )
    head, *parts = template.split("{")
    if "}" in head:
        raise _refused(where, "has an unmatched brace", "template_field", path)
    fields: list[str] = []
    literals = [head]
    for part in parts:
        name, closed, text = part.partition("}")
        if not closed or "}" in text:
            raise _refused(where, "has an unmatched brace", "template_field", path)
        if not re.fullmatch(FIELD_NAME, name):
            raise _refused(
                where, f"placeholder {{{name}}} is not a field name", "template_field", path
            )
        if name not in allowed:
            raise _refused(where, _unknown_field(name, context), "template_field", path)
        fields.append(name)
        literals.append(text)
    return tuple(fields), tuple(literals)


def _finder(source: str, names: frozenset[str], case_sensitive: bool) -> Any:
    """The pattern with its named groups made non-capturing, compiled to keep no group:
    RE2 then finds a match's span by DFA alone, where any group makes it read the whole
    span again to place the groups, at a cost of the span times the program. Each group
    name's opener stands once in the text (`compile` refuses a second), so the rewrite
    keeps the language and compiles."""
    for group in names:
        source = source.replace(f"(?P<{group}>", "(?:").replace(f"(?<{group}>", "(?:")
    return compile_caller_regex(
        source, case_sensitive=case_sensitive, match_only=True, max_mem=PATTERN_MEM_MAX
    )


def canonical_json(rule: ReferenceRule) -> str:
    """The rule's canonical JSON, sorted, without blanks and without the fields at their
    default: its digest's input and the `compiled_json` cache key. A field a later build
    adds with a default therefore changes no stored rule's digest, and builds N-1 and N
    digest one rule alike; what a default means never changes, since every rule that
    leaves the field out would change with it."""
    return json.dumps(
        rule.model_dump(mode="json", exclude_defaults=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


@functools.lru_cache(maxsize=64)
def compiled_json(rule_json: str, context_fields: frozenset[str]) -> Compiled:
    """`compile` cached by the rule's canonical JSON (`canonical_json`): the derive
    path's entry. Process-wide and holding tenants' rules, so bounded twice: 64 entries,
    and RE2 keeps each program, its DFA caches included, within `PATTERN_MEM_MAX`. The
    four programs `match` searches (the finder, the reader, the negation window and the
    negative patterns) bound an entry at 32 MiB, so a full cache holds at most 2 GiB."""
    return compile(ReferenceRule.model_validate_json(rule_json), context_fields=context_fields)


# ---- prepare: a text's structure, read once per item ----


class _Spans(NamedTuple):
    spans: list[tuple[int, int]]  # sorted and disjoint
    # Where the scan stopped at its bound, the start of the first match it did not read:
    # the structure past it is unknown. None when the scan read the whole text.
    end: int | None


class _Hidden(NamedTuple):
    blocks: list[tuple[int, int]]  # fenced blocks
    code: _Spans  # fenced blocks and code spans
    comments: _Spans  # HTML comments; read in the same pass, so `end` is code's


_FENCE: Final = _binding(
    compile_caller_regex(r"(?m)^[ \t]{0,3}(?:\x60{3,}|~{3,})", match_only=True)
)
# A fence line (group 1) or a code span on one line (group 2), and with `_HIDING` a
# comment's `<!--` (group 3): one search finds whichever opens first.
_CODE_SOURCE: Final = r"(?m)(^[ \t]{0,3}(?:\x60{3,}|~{3,}))|(\x60[^\x60\n]+\x60)"
_CODE: Final = _binding(compile_caller_regex(_CODE_SOURCE))
_HIDING: Final = _binding(compile_caller_regex(f"{_CODE_SOURCE}|({OPEN})"))
_QUOTE: Final = compile_caller_regex(r"(?m)^[ \t]{0,3}>[^\n]*", match_only=True)
# An ATX heading line, as CommonMark reads one: up to three spaces, one to six `#`, then
# a blank and its text, or nothing. An empty heading (`##`) ends the section before it,
# though `section_split`, which names sections, skips it.
_HEADING: Final = compile_caller_regex(r"(?m)^ {0,3}#{1,6}(?:[ \t][^\n]*|\r)?$", match_only=True)


@dataclass(slots=True)
class Prepared:
    """One text and its structure, each scan read on first use and kept for every rule
    of the item."""

    text: str
    data: bytes = field(repr=False)  # `text` as UTF-8, which every rule's search reads
    # (character, byte) offsets of `text` converted so far, sorted (`_byte_at`)
    _offsets: list[tuple[int, int]] = field(
        default_factory=lambda: [(0, 0)], init=False, repr=False
    )
    _hidden: _Hidden | None = field(default=None, init=False, repr=False)
    _quotes: _Spans | None = field(default=None, init=False, repr=False)
    # (casefolded heading, body start, body end), by body start
    _sections: list[tuple[str, int, int]] | None = field(default=None, init=False, repr=False)


def prepare(text: str) -> Prepared:
    """`text` ready for every rule of its item, each lone surrogate as `?`, as
    `as_valid_unicode` reads it: RE2 reads UTF-8, which cannot hold one, and one
    character for one keeps every offset."""
    try:
        return Prepared(text, text.encode())
    except UnicodeEncodeError:  # a lone surrogate
        data = text.encode("utf-8", "replace")
        return Prepared(data.decode(), data)


def code_spans(p: Prepared) -> list[tuple[int, int]]:
    """Fenced blocks and inline code spans outside HTML comments, sorted."""
    return _hidden(p).code.spans


def code_end(p: Prepared) -> int | None:
    """Where the scan `code_spans` reads stopped at its bound: past it no code is known.
    None when it read the whole text."""
    return _hidden(p).code.end


def comment_spans(p: Prepared) -> list[tuple[int, int]]:
    """HTML comments outside code, sorted."""
    return _hidden(p).comments.spans


def quote_spans(p: Prepared) -> list[tuple[int, int]]:
    """Lines starting with `>`, sorted."""
    return _quotes(p).spans


def section_spans(p: Prepared, names: Sequence[str]) -> list[tuple[int, int]]:
    """The bodies of the sections whose heading is one of `names` (case and surrounding
    blanks ignored), sorted and merged. A body runs from the end of its heading line to
    the next heading of the same or a higher level; a heading inside a fenced block is
    none, and no body reaches past the point a scan stopped at its bound."""
    if p._sections is None:
        p._sections = _sections(p)
    wanted = {n.strip().casefold() for n in names} - {""}  # an empty heading is no name
    merged: list[tuple[int, int]] = []
    for heading, start, end in p._sections:
        if heading not in wanted or start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _hidden(p: Prepared) -> _Hidden:
    """Fenced blocks, code spans and HTML comments, read in one pass where whichever
    opens first wins, as `server.code.domain.markdown_code` reads them: a fence or a
    backtick inside a comment hides nothing, and a `<!--` inside code opens no comment.
    A fence opens and closes as CommonMark and `section_split` read it, and an unclosed
    one runs to the end of the text. `markdown_code` reads fences more loosely (any
    indent, text after a closing fence), and this reading is the one reference rules
    keep. A comment ends as HTML ends it (`server.core.html_comments`); one that nothing
    ends hides nothing, and no later `<!--` is read, since none of them has an end
    either."""
    if p._hidden is not None:
        return p._hidden
    text = p.text
    # ASCII with each other character as `?`: one byte per character, so a byte offset is
    # the character offset, and every mark the pass reads is ASCII. An ASCII text's UTF-8
    # is that already.
    data = p.data if len(p.data) == len(text) else text.encode("ascii", "replace")
    n = len(data)
    blocks: list[tuple[int, int]] = []
    inline: list[tuple[int, int]] = []
    comments: list[tuple[int, int]] = []
    finder, at, read = _HIDING, 0, 0
    opened, opener = 0, ""  # the open fenced block's start and its fence run
    end: int | None = None
    while (spans := (_FENCE if opener else finder).Match(_UNANCHORED, data, at, n))[0][0] >= 0:
        start, stop = spans[0]
        if read == EXCLUSION_SPANS_MAX:
            end = start
            break
        read += 1
        if opener:  # a fence line inside the open block
            at = _line_end(text, stop)
            if closes_fence(text[start:at], opener):
                blocks.append((opened, at))
                opener = ""
        elif spans[1][0] >= 0:
            line_end = _line_end(text, stop)
            if opener := fence_marker(text[start:line_end]):
                opened, at = start, line_end
            else:  # a backtick run with a backtick after it: a code span ("```a``` b")
                at = start + 1
        elif spans[2][0] >= 0:
            inline.append((start, stop))
            at = stop
        elif (close := comment_close(text, start)) is None:
            finder = _CODE  # the search reads on from `at` for code alone
        else:
            comments.append((start, close.end))
            at = close.end
    if opener:
        blocks.append((opened, n if end is None else end))
    p._hidden = _Hidden(blocks, _Spans(sorted(blocks + inline), end), _Spans(comments, end))
    return p._hidden


def _line_end(text: str, at: int) -> int:
    end = text.find("\n", at)
    return len(text) if end < 0 else end


def _quotes(p: Prepared) -> _Spans:
    if p._quotes is not None:
        return p._quotes
    spans: list[tuple[int, int]] = []
    end: int | None = None
    for m in _QUOTE.finditer(p.text):
        if len(spans) == EXCLUSION_SPANS_MAX:
            end = m.start()
            break
        spans.append(m.span())
    p._quotes = _Spans(spans, end)
    return p._quotes


def _sections(p: Prepared) -> list[tuple[str, int, int]]:
    text = p.text
    blocks, code, _ = _hidden(p)
    stop = len(text) if code.end is None else code.end
    sections: list[tuple[str, int, int]] = []
    opened: list[tuple[int, str, int]] = []  # (level, heading, body start), levels rising
    read = 0
    for m in _HEADING.finditer(text, 0, stop):
        start, end = m.span()
        if read == EXCLUSION_SPANS_MAX:
            stop = start
            break
        read += 1
        if inside(blocks, start):
            continue
        line = text[start:end].lstrip(" ")
        title = line.lstrip("#")
        level = len(line) - len(title)
        while opened and opened[-1][0] >= level:
            _, heading, body = opened.pop()
            sections.append((heading, body, start))
        opened.append((level, without_closing_hashes(title).strip().casefold(), end))
    sections.extend((heading, body, stop) for _, heading, body in opened)
    sections.sort(key=lambda s: s[1])
    return sections


def inside(spans: Sequence[tuple[int, int]], at: int) -> bool:
    """`at` lies in one of the sorted, disjoint `spans`."""
    i = bisect_right(spans, (at, sys.maxsize)) - 1
    return i >= 0 and at < spans[i][1]


def disjoint(ranges: Iterable[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    """`ranges` sorted, those that overlap or touch joined into one."""
    out: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return tuple(out)


def _overlaps(spans: Sequence[tuple[int, int]], span: tuple[int, int]) -> bool:
    """`span` overlaps one of the sorted, disjoint `spans`: the last that starts before
    it ends, since their ends rise with their starts, ends past its start."""
    i = bisect_left(spans, (span[1], -1)) - 1
    return i >= 0 and spans[i][1] > span[0]


# ---- match ----


@dataclass(frozen=True, slots=True)
class MatchContext:
    container: Mapping[str, str] = field(default_factory=dict)  # the item's container fields
    highest_known: int | None = None  # the highest number known in the item's container
    within: tuple[int, int] | None = None  # one section's span (applies_to.sections)
    # Passages whose text gives no match, as sorted, disjoint ranges (`disjoint`): a
    # candidate that overlaps one is counted `hidden` before the dedupe and the limit, so
    # a value it holds is still matched where it shows.
    hidden: Sequence[tuple[int, int]] = ()


@dataclass(slots=True)
class Budget:
    limit: int  # distinct accepted matches left for the item, shared by its rules
    scan_max: int  # candidates left for the item

    @classmethod
    def for_item(cls, limit: int) -> Budget:
        return cls(limit, max(2 * limit, SCAN_FLOOR))


@dataclass(slots=True)
class Reads:
    """The characters the scans that share it may read of one item: the text each one
    searches and each candidate's exclusion windows, paid in text order as a scan reads
    them. RE2 bounds a scan's time per character, never in all, so a caller bounds the
    scans of rules it does not ship by this (docs/architecture/links.md#linear-time)."""

    chars: int

    def spend(self, n: int) -> bool:
        """Take `n` characters; False, with none left, when fewer than `n` are."""
        if n > self.chars:
            self.chars = 0
            return False
        self.chars -= n
        return True


# The distinct (address, outputs) a rule's scans of one item accepted.
Seen = set[tuple[str, tuple["OutputHit", ...]]]
# `_excluded`'s answer for a candidate whose windows the reads cannot pay for.
_UNREAD: Final = "unread"


@dataclass(frozen=True, slots=True)
class OutputHit:
    type: Literal["link", "mention", "key"]
    relation: str = ""
    entity_kind: str = ""
    kind: str = ""
    value: str = ""  # a mention's or key's capture, casefolded


@dataclass(frozen=True, slots=True)
class Match:
    span: tuple[int, int]  # the reference's characters in the text
    text: str  # the matched text, cut to CAPTURE_CHARS_MAX
    captures: Mapping[str, str]  # folded names, each cut to CAPTURE_CHARS_MAX
    container: str  # "/".join of the container fields the address used; '' without
    bare: bool  # every container field came from the item's context
    address: str  # '' when dropped before the template was filled
    outputs: tuple[OutputHit, ...]
    outcome: str  # "accepted" or a reason in REASONS


@dataclass(slots=True)
class MatchResult:
    matches: list[Match]  # accepted, distinct by (address, outputs), in text order
    # every reason, plus "matched", "repeated", "range_unchecked" and "hidden"
    counts: Counter[str]
    sample: list[Match]  # the first SAMPLE_MAX candidates that were not accepted
    # the scan stopped short, at the scan budget or the reads, so text went unread
    saturated: bool = False

    @property
    def links(self) -> list[Match]:
        return [m for m in self.matches if any(o.type == "link" for o in m.outputs)]

    @property
    def mentions(self) -> list[Match]:
        return [m for m in self.matches if any(o.type == "mention" for o in m.outputs)]

    @property
    def keys(self) -> list[Match]:
        return [m for m in self.matches if any(o.type == "key" for o in m.outputs)]

    @property
    def dropped(self) -> int:
        return sum(self.counts[r] for r in DROPS)


def match(
    c: Compiled,
    p: Prepared,
    ctx: MatchContext,
    budget: Budget,
    *,
    reads: Reads | None = None,
    seen: Seen | None = None,
) -> MatchResult:
    """The rule's matches in the text, or in `ctx.within`. Each candidate spends one of
    `budget.scan_max` and each distinct accepted match one of `budget.limit`; a candidate
    past the scan budget is not read (`saturated`), one past the limit is `capped`, and
    one in a passage of `ctx.hidden` is counted `hidden` and never sampled. With
    `reads`, the scan pays for what it reads as it reads it: the text up to each
    candidate, then the candidate's exclusion windows, then the text past the last one.
    Its search stops where the characters left run out, at the last blank, line end or
    list separator before that point (`_STOPS`), or at that point without one, and at a
    window it cannot pay for, both `saturated`; the candidates early in a long text are
    read with their windows. `seen` holds the matches of the rule's earlier scans of the
    item, so a reference in two fields or sections is matched once, `repeated` after."""
    res = MatchResult([], Counter(), [])
    text = p.text
    lo, hi = ctx.within or (0, len(text))
    searched = _Searched.of(p, lo, hi, reads)
    # The container fields the template uses, in the context's order, as the template
    # spells them, so a reference naming the item's own container compares equal.
    own = {f: v.lower() if f in c.lower else v for f, v in ctx.container.items() if f in c.fields}
    context = ctx.container if c.rule.address.context == "container" else {}
    scans: list[tuple[_Spans, str]] | None = None
    seen = set() if seen is None else seen

    def note(outcome: str, span: tuple[int, int], caps: Mapping[str, str], got: _Resolved) -> None:
        res.counts[outcome] += 1
        if len(res.sample) < SAMPLE_MAX:
            res.sample.append(_match_of(text, span, caps, got, outcome))

    for start, end, at, stop in _candidates(c, p, searched, reads):
        if budget.scan_max <= 0:
            res.saturated = True
            break
        budget.scan_max -= 1
        if end - start > MATCH_CHARS_MAX:
            note("too_long", (start, end), {}, _NONE)
            continue
        # Without line_start the reference is the candidate, so its groups are read only
        # once no exclusion drops it.
        skip, caps = _read(c, p.data, at, stop) if c.ref_group else (0, None)
        span = (start + skip, end)
        if ctx.hidden and _overlaps(ctx.hidden, span):
            res.counts["hidden"] += 1
            continue
        if scans is None:
            scans = _scans(c.rule.exclusions, p)
        if reason := _excluded(c, text, span, scans, reads):
            if reason == _UNREAD:
                res.saturated = True
                break
            note(reason, span, {}, _NONE)
            continue
        if caps is None:
            caps = _read(c, p.data, at, stop)[1]
        got = _resolve(c, caps, context, own, ctx)
        if isinstance(got, str):
            note(got, span, caps, _NONE)
        elif (key := (got.address, got.outputs)) in seen:
            res.counts["repeated"] += 1
        elif budget.limit <= 0:
            note("capped", span, caps, got)
        else:
            budget.limit -= 1
            seen.add(key)
            res.counts["matched"] += 1
            if got.unchecked:
                res.counts["range_unchecked"] += 1
            res.matches.append(_match_of(text, span, caps, got, "accepted"))
    res.saturated = res.saturated or searched.cut
    return res


# Where a scan that runs out of reads may stop before the point they reach, so no
# reference is read in part: a blank or line end (any Unicode whitespace) or a list
# separator, ASCII or CJK.
_STOPS: Final = re.compile(r"[\s,;\u3001\u3002\uff0c\uff1b]")


def _byte_at(p: Prepared, chars: int) -> int:
    """The offset in `p.data` of character `chars` of `p.text`, converted from the
    nearest offset converted before it and kept: the sections of a text, read in order,
    cost its length once, and each later rule's scans of them nothing more."""
    if len(p.data) == len(p.text):  # a byte offset is the character offset
        return chars
    if chars == len(p.text):
        return len(p.data)
    offsets = p._offsets
    i = bisect_right(offsets, (chars, sys.maxsize)) - 1
    at, byte = offsets[i]
    if at != chars:
        byte += _CHARS_TO_BYTES(p.data, byte, chars - at)
        offsets.insert(i + 1, (chars, byte))
    return byte


@dataclass(slots=True)
class _Searched:
    """The text a scan's finder searches, `[lo, hi)` in characters and `[lo_byte,
    hi_byte)` in the item's UTF-8. With `Reads`, `hi` moves back to where the characters
    left run out (`limit`), and `cut` says text was left unread."""

    lo: int
    hi: int
    lo_byte: int
    hi_byte: int
    cut: bool = False
    # `hi` stops inside a word, with no blank or separator within reach: a candidate that
    # reaches it may run on past it.
    split: bool = False
    # Where `hi` may stop (`_STOPS`) in the text every move lies in, found at the first.
    stops: list[int] | None = None

    @classmethod
    def of(cls, p: Prepared, lo: int, hi: int, reads: Reads | None) -> _Searched:
        """`p.text[lo:hi]`, cut within `reads` before its end's offset is converted, so a
        long text costs no more than the characters left (`_byte_at`)."""
        searched = cls(lo, hi, 0, 0)
        if reads is not None and hi - lo > reads.chars:
            searched.hi, searched.cut = searched.stop(p.text, lo, lo + reads.chars), True
        searched.lo_byte = _byte_at(p, lo)
        searched.hi_byte = _byte_at(p, searched.hi)
        return searched

    def limit(self, text: str, at: int, left: int) -> None:
        """Move `hi` back within `left` characters of `at` when it lies past them
        (`stop`). `hi_byte` moves by the UTF-8 of the text skipped, and `hi` only moves
        back, so the moves convert no more than the text in all."""
        if self.hi - at > left:
            end = self.stop(text, at, at + left)
            self.hi_byte -= len(text[end : self.hi].encode())
            self.hi, self.cut = end, True

    def stop(self, text: str, at: int, end: int) -> int:
        """The last place in `text[at:end]` a stop may fall (`_STOPS`), or `end` without
        one, `split`. The places are found once, at the first stop, over its text: every
        later one lies in it, since `at` only moves on and `hi` back, so each costs a
        binary search."""
        if self.stops is None:
            self.stops = [m.start() for m in _STOPS.finditer(text, at, end)]
        i = bisect_left(self.stops, end) - 1
        self.split = i < 0 or self.stops[i] < at
        return end if self.split else self.stops[i]


def _candidates(
    c: Compiled, p: Prepared, searched: _Searched, reads: Reads | None
) -> Iterator[tuple[int, int, int, int]]:
    r"""Each finder match in the text `searched` holds, as its character span and its byte
    span in `p.data`: every rule searches the UTF-8 its item encoded once, and each
    offset is converted once, from the one before it. With `reads`, each search first
    moves the stop within the characters left, which the windows paid since the last
    search spent, then pays for the text it read: to the match's end, or to the stop
    when it finds none. A match that reaches a stop inside a word ends the search
    unread: the reference may run on past it, and a pattern that ends at `\b` finds
    none there, since RE2 reads the text past a stop as context."""
    data = p.data
    ascii_text = len(data) == len(p.text)
    chars, byte = searched.lo, searched.lo_byte  # where the next search starts
    while True:
        if reads is not None:
            searched.limit(p.text, chars, reads.chars)
        first, last = c.finder.Match(_UNANCHORED, data, byte, searched.hi_byte)[0]
        if first < 0 or (searched.split and last == searched.hi_byte):
            break
        if ascii_text:
            start, end = first, last
        else:
            start = chars + _BYTES_TO_CHARS(data, byte, first)
            end = start + _BYTES_TO_CHARS(data, first, last)
        if reads is not None:
            reads.spend(end - chars)
        chars, byte = end, last
        yield start, end, first, last
        if last == first:  # never: `compile` refuses a pattern that matches empty text
            return
    if reads is not None:
        reads.spend(searched.hi - chars)


@dataclass(frozen=True, slots=True)
class _Resolved:
    address: str
    outputs: tuple[OutputHit, ...]
    container: str
    bare: bool
    unchecked: bool  # a range check abstained


_NONE: Final = _Resolved("", (), "", False, False)  # a candidate dropped before its address


def _resolve(
    c: Compiled,
    caps: Mapping[str, str],
    context: Mapping[str, str],
    own: Mapping[str, str],
    ctx: MatchContext,
) -> _Resolved | str:
    """The reference's address, outputs and container, or the reason it drops."""
    fields = _fields(c.fields, caps, context)
    if fields is None:
        return "unknown_container"
    for f in c.lower:
        fields[f] = fields[f].lower()
    same = bool(own) and all(fields[f] == v for f, v in own.items())
    # Validators and outputs read a template field as the address holds it.
    values = {**caps, **fields}
    # A range check knows the item's own container's highest number alone: another
    # container's numbers are unknown.
    highest = ctx.highest_known if same else None
    if reason := _validate(c, values, highest):
        return reason
    # A mention or key of a group the match left empty names nothing, as a validator of
    # one refuses it.
    if (outputs := _outputs(c.rule.output, values)) is None:
        return "invalid"
    if not (address := _fill(c, fields)):
        return "template_invalid"
    return _Resolved(
        address=address,
        outputs=outputs,
        container="/".join(fields[f] for f in own),
        bare=bool(own) and not any(f in caps for f in own),
        unchecked=c.ranged and highest is None,
    )


def _match_of(
    text: str, span: tuple[int, int], caps: Mapping[str, str], got: _Resolved, outcome: str
) -> Match:
    return Match(
        span=span,
        text=text[span[0] : min(span[1], span[0] + CAPTURE_CHARS_MAX)],
        captures={k: v[:CAPTURE_CHARS_MAX] for k, v in caps.items()},
        container=got.container,
        bare=got.bare,
        address=got.address,
        outputs=got.outputs,
        outcome=outcome,
    )


def _read(c: Compiled, data: bytes, at: int, stop: int) -> tuple[int, dict[str, str]]:
    r"""How many characters into the candidate `data[at:stop]` the reference starts, and
    each folded name's first non-empty group (a name with none is left out). RE2 reads
    the groups over the candidate alone, with the whole text as the context its `^`, `$`
    and `\b` see at the ends; the finder and `regex` read one language, so the candidate
    matches there."""
    spans = c.reader.Match(_ANCHOR_BOTH, data, at, stop)
    caps: dict[str, str] = {}
    for stem, indexes in c.folds:
        for i in indexes:
            a, b = spans[i]
            if b > a:
                caps[stem] = data[a:b].decode()
                break
    # The line-start prefix is blanks and a bullet: its bytes are its characters. Group 0
    # starts at `at`, so without the prefix the reference starts with the candidate.
    return spans[c.ref_group][0] - at, caps


def _fields(
    names: tuple[str, ...], caps: Mapping[str, str], context: Mapping[str, str]
) -> dict[str, str] | None:
    """Each placeholder's value: its capture, else the item's container field; None when
    one has neither."""
    fields: dict[str, str] = {}
    for name in names:
        if not (value := caps.get(name) or context.get(name, "")):
            return None
        fields[name] = value
    return fields


def _scans(exclusions: Exclusions, p: Prepared) -> list[tuple[_Spans, str]]:
    scans = []
    if exclusions.fenced_code:
        scans.append((_hidden(p).code, "excluded_code"))
    if exclusions.html_comments:
        scans.append((_hidden(p).comments, "excluded_comment"))
    if exclusions.quotes:
        scans.append((_quotes(p), "excluded_quote"))
    return scans


def _excluded(
    c: Compiled,
    text: str,
    span: tuple[int, int],
    scans: list[tuple[_Spans, str]],
    reads: Reads | None = None,
) -> str:
    """The first exclusion that applies to a reference at `span`, or ''. Past the point a
    structure scan stopped at its bound nothing is read, so no link comes from text whose
    structure is unknown. Each window searched is paid from `reads`, and one it cannot
    pay for is not searched (`_UNREAD`)."""
    s, e = span
    if any(spans.end is not None and s >= spans.end for spans, _ in scans):
        return "excluded_saturated"
    for spans, reason in scans:
        if inside(spans.spans, s):
            return reason
    # Each search reads a bounded slice, so a text of one long line costs no more.
    window = c.rule.exclusions.negation_window
    if c.negation is not None and window is not None:
        # The window ends at the reference and starts at its line or `window_chars` back.
        # The slice adds one character each side, which bounds a term but is never part
        # of one: before, the newline that starts the line, one put before the text's
        # start, or the character before a cut inside a line; after, the reference's
        # first, so a term that runs into the reference's word is none.
        floor = max(0, s - window.window_chars)
        line = text.rfind("\n", floor, s)
        cut = line if line >= 0 else floor - 1
        data = text[cut : s + 1].encode() if cut >= 0 else b"\n" + text[: s + 1].encode()
        if reads is not None and not reads.spend(s + 1 - cut):
            return _UNREAD
        if _found(c.negation, data, 0, len(data)):
            return "excluded_negation"
    if c.negative is not None:
        # The reference's line, at most `_NEGATIVE_REACH` characters each side, searched
        # in context, so a cut inside a word leaves no word boundary there.
        floor = max(0, s - _NEGATIVE_REACH)
        line = text.rfind("\n", floor, s)
        start = line + 1 if line >= 0 else floor
        stop = text.find("\n", e, e + _NEGATIVE_REACH)
        stop = min(len(text), stop if stop >= 0 else e + _NEGATIVE_REACH)
        if reads is not None and not reads.spend(stop - start):
            return _UNREAD
        if _found(c.negative, *_context(text, start, stop)):
            return "excluded_pattern"
    return ""


def _validate(c: Compiled, values: Mapping[str, str], highest: int | None) -> str:
    """The first validator's refusal, `invalid` or `out_of_range`, or ''. A range check
    refuses a number past `highest` plus its margin, and abstains without `highest`."""
    for v, known in zip(c.rule.validators, c.known, strict=True):
        value = values.get(v.capture, "")
        if isinstance(v, KnownSet):
            if (value if v.case_sensitive else value.casefold()) not in known:
                return "invalid"
        elif isinstance(v, Checksum):
            if not _CHECKSUMS[v.algorithm](value):
                return "invalid"
        else:
            if not (value.isascii() and value.isdigit()):
                return "invalid"
            number = int(value)
            if number < v.min:
                return "invalid"
            if highest is not None and number > highest + v.margin:
                return "out_of_range"
    return ""


_CHECKSUMS: Final[Mapping[str, Callable[[str], bool]]] = {
    "luhn": luhn,
    "mod97": mod97,
    "mod11": mod11,
}


def _fill(c: Compiled, fields: Mapping[str, str]) -> str:
    """The filled template, or '' when a value holds a blank, a control character or a
    brace, or the address passes the stored bound."""
    out = [c.literals[0]]
    for name, text in zip(c.fields, c.literals[1:], strict=True):
        value = fields[name]
        if not value.isprintable() or " " in value or "{" in value or "}" in value:
            return ""
        out += (value, text)
    address = "".join(out)
    return address if len(address) <= ADDRESS_CHARS_MAX else ""


def _outputs(
    outputs: Sequence[LinkOutput | MentionOutput | KeyOutput], values: Mapping[str, str]
) -> tuple[OutputHit, ...] | None:
    """Each output of the match, or None when a mention's or key's capture is empty."""
    hits = []
    for o in outputs:
        if isinstance(o, LinkOutput):
            hits.append(OutputHit("link", relation=o.relation))
            continue
        if not (value := values.get(o.capture, "").casefold()):
            return None
        if isinstance(o, MentionOutput):
            hits.append(OutputHit("mention", entity_kind=o.entity_kind, value=value))
        else:
            hits.append(OutputHit("key", kind=o.kind, value=value))
    return tuple(hits)


# ---- Loom's shipped rules ----


@functools.cache
def default_rules() -> tuple[ReferenceRule, ...]:
    """Loom's shipped rules, validated; each compiles (tested), so a bad file fails CI."""
    data = json.loads(_DEFAULTS_FILE.read_text(encoding="utf-8"))
    return tuple(ReferenceRule.model_validate(rule) for rule in data["rules"])


def default_rule(rule_id: str) -> ReferenceRule:
    """One shipped rule by id; KeyError names the ids there are."""
    for rule in default_rules():
        if rule.id == rule_id:
            return rule
    known = ", ".join(rule.id for rule in default_rules())
    raise KeyError(f"no shipped reference rule {rule_id!r}; the shipped rules are {known}")
