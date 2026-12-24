"""Machine blocks and boilerplate (docs/guides/source-profiles.md#machine-blocks): what a
source profile's `blocks` read of an item's text, the links their keys state, and what
its `boilerplate` strips before the item is stored.

A block is a fenced block whose info string's first word is a block rule's marker, or an
HTML comment whose first word is one, holding `key: value` lines, YAML or a JSON object. A
block is malformed when it does not parse, invalid when it misses a required key or holds
a value its key does not allow; either is ignored and reported. Of each rule's valid
blocks the last in document order wins: one by a listed author sets facets
(`facet_blocks`), and any states links through a profile extractor (`link_blocks`),
strong only for a listed author whom a trust entry names. A rule lists an author by
email, by user id or, marked `name:`, by display name, and each entry matches only the
author's key of its own kind (`listed_key`), so a display name never passes for an
email or an id.

A strip removes a heading's section with the deeper sections under it, or a pattern's
matches, and the offsets the stored text's hidden passages and turns hold are carried onto
what is left (`remapper`). Pure: no I/O. The scan runs fixed, linear line patterns over
the text; the only patterns a caller supplies are the strip rules', which it compiles.
"""

from __future__ import annotations

import re
import textwrap
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Container, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import accumulate
from typing import Any, Final, Literal

from server.core.hashing import as_valid_unicode
from server.core.html_comments import OPEN, comment_close
from server.core.strict_json import decode_json
from server.core.yaml_shape import FRONTMATTER_BYTES_MAX, YamlLoadError, YamlShapeError
from server.core.yaml_shape import load_mapping as load_yaml
from server.knowledge.domain import extraction, hidden_text, reference_rules, trust_policy
from server.knowledge.domain.addresses import holds_contact, is_person_address
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.facets import norm_heading
from server.knowledge.domain.frontmatter import property_text
from server.knowledge.domain.hidden_text import HiddenMarks
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    Contribution,
    DeriveInput,
    LinkAssertion,
    block_asserter,
)
from server.knowledge.domain.section_split import (
    Section,
    closes_fence,
    detect_sections,
    heading_start,
)
from server.knowledge.domain.source_profile import (
    BlockRule,
    BoilerplateRule,
    strip_entry,
)

BLOCK_BYTES_MAX: Final = FRONTMATTER_BYTES_MAX  # a larger body is malformed
BLOCKS_SCANNED_MAX: Final = 200  # not a setting: the blocks read of one item
BLOCK_YAML_DEPTH: Final = 3  # not a setting: a block holds flat keys and lists
STRIP_MATCHES_MAX: Final = 1_000  # not a setting: the matches one pattern strips of an item
# not a setting: the distinct identifiers one block value links, and its candidates
_LINKS_PER_VALUE: Final = 64
_SCAN_PER_VALUE: Final = 256
MALFORMED: Final = "block_malformed"
MISSING_REQUIRED: Final = "block_missing_required"
INVALID_ENUM: Final = "block_invalid_enum"
UNTRUSTED: Final = "block_untrusted"
# The prefix of a block rule's origin in the trust policy: `block:<id>`.
ORIGIN_PREFIX: Final = "block:"
# The prefix of a block rule's `authors` entry that names a display name.
NAME_ENTRY: Final = "name:"

# A line that may open or close a fence, with the rest of its line, or open an HTML
# comment: past its indentation, a run of three or more backticks or tildes
# (`section_split.fence_marker`), or `<!--`. Linear: a match never crosses a newline,
# and each line start is tried once. `_REST_OPENS` reads the text after a comment on its
# line the same way.
_LINE_OPENS: Final = re.compile(r"^[^\S\n]*(?:(`{3,}|~{3,})([^\n]*)|<!--)", re.MULTILINE)
_REST_OPENS: Final = re.compile(r"[^\S\n]*(?:(`{3,}|~{3,})([^\n]*)|<!--)")
# A comment's first word, read up to the comment's close.
_FIRST_WORD: Final = re.compile(r"\s*(\S+)")

BlockState = Literal["valid", "invalid", "malformed"]
type Values = dict[str, tuple[str, ...]]
# A key an author is known by, case-folded, with its kind: a display name, an email, or a
# user id (a store id or an upstream id).
type AuthorKey = tuple[Literal["name", "email", "id"], str]


@dataclass(frozen=True, slots=True)
class RawBlock:
    """One block a scan found: its rule, its span in the text and its body."""

    rule: BlockRule
    start: int  # the opener's offset
    end: int  # just past the closer
    body: str


@dataclass(frozen=True, slots=True)
class BlockOutcome:
    """One block read: its author (case-folded, '' when none is known), the keys its rule
    lists that author by, the declared keys' values, and whether it holds."""

    rule: BlockRule
    start: int
    end: int
    author: str
    # Each matched by an entry of its own kind (`listed_key`); none: an unlisted author.
    listed_keys: tuple[str, ...]
    values: Mapping[str, tuple[str, ...]]
    state: BlockState
    reason: str = ""  # block_malformed, block_missing_required or block_invalid_enum

    @property
    def trusted(self) -> bool:
        """Whether the rule lists the block's author."""
        return bool(self.listed_keys)


@dataclass(frozen=True, slots=True)
class Evaluated:
    """An item's blocks: by rule id, the last valid block by a listed author
    (`facet_blocks`) and the last valid one by anyone, a listed author's first
    (`link_blocks`); the counts `block_untrusted`, `block_invalid`, `block_malformed`
    and `block_scan_capped`; (rule id, reason) of each block ignored; and every block
    read, in document order, for a preview."""

    facet_blocks: Mapping[str, BlockOutcome] = field(default_factory=dict)
    link_blocks: Mapping[str, BlockOutcome] = field(default_factory=dict)
    counts: Mapping[str, int] = field(default_factory=dict)
    issues: tuple[tuple[str, str], ...] = ()
    outcomes: tuple[BlockOutcome, ...] = ()


# ---- reading blocks ----


def scan(text: str, rules: Sequence[BlockRule]) -> tuple[list[RawBlock], int]:
    """The blocks of `rules` in `text`, in document order, at most BLOCKS_SCANNED_MAX,
    and how many past it. A fence whose info string's first word is a marker (any case)
    is a block to its closing fence; a fence of any other info string is skipped whole,
    so a marker quoted in code is none. Outside fences, a line that opens an HTML
    comment is a block when the comment's first word is a marker: the rest of the
    comment is its body, and the text after it on its line is read as a line. An
    unended comment hides the rest. One pass: a search skips every line that can open or
    close neither (`_LINE_OPENS`), and only the others are read here."""
    markers: dict[str, BlockRule] = {}
    for r in rules:
        markers.setdefault(r.marker.casefold(), r)
    found: list[RawBlock] = []
    past = 0
    opener, rule, start, body_start = "", None, 0, 0
    pos = 0  # where the text not yet read starts: past a comment, mid-line
    for m in _LINE_OPENS.finditer(text):
        if m.start() < pos:  # inside a comment read before
            continue
        run, rest = m.group(1, 2)
        if opener:
            if run is not None and closes_fence(m.group(0), opener):
                if rule is not None:
                    if len(found) < BLOCKS_SCANNED_MAX:
                        body = text[body_start : m.start()].removesuffix("\n")
                        found.append(RawBlock(rule, start, m.end(), body))
                    else:
                        past += 1
                opener, rule = "", None
            continue
        line = m
        while True:
            if run is not None:
                # A backtick fence's info string holds no backtick (`fence_marker`).
                if run[0] != "`" or "`" not in rest:
                    opener, start, body_start = run, line.start(), line.end() + 1
                    words = rest.split(maxsplit=1)
                    rule = markers.get(words[0].casefold()) if words else None
                break
            at = line.end() - len(OPEN)
            close = comment_close(text, at)
            if close is None:
                return found, past
            word = _FIRST_WORD.match(text, line.end(), close.start)
            if word and (marked := markers.get(word[1].casefold())) is not None:
                if len(found) < BLOCKS_SCANNED_MAX:
                    found.append(RawBlock(marked, at, close.end, text[word.end() : close.start]))
                else:
                    past += 1
            pos = close.end
            if text[pos : pos + 1] in ("\n", "") or (after := _REST_OPENS.match(text, pos)) is None:
                break
            line, (run, rest) = after, after.group(1, 2)
    return found, past


def _kv(body: str, declared: Container[str]) -> dict[str, Any] | None:
    """The `key: value` lines of `body` whose key, case-folded, is `declared`; None for a
    line with no colon or no key, or a declared key given twice. Another key is skipped
    unread, given twice or not."""
    out: dict[str, Any] = {}
    for line in body.split("\n"):
        if not line.strip():
            continue
        key, colon, value = line.partition(":")
        key = key.strip()
        if not colon or not key:
            return None
        if (folded := key.casefold()) not in declared:
            continue
        if folded in out:
            return None
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            out[folded] = [v for part in value[1:-1].split(",") if (v := part.strip())]
        else:
            out[folded] = value
    return out


def _mapping(raw: RawBlock) -> dict[str, Any] | None:
    match raw.rule.format:
        case "kv":
            return _kv(raw.body, raw.rule.fields)
        case "yaml":
            try:
                # A comment's body starts on its marker's line, ahead of the indentation of
                # the lines under it, which YAML reads.
                _, data = load_yaml(textwrap.dedent(raw.body), max_depth=BLOCK_YAML_DEPTH)
            except (YamlShapeError, YamlLoadError):
                return None
            return data
        case "json":
            try:
                data = decode_json(raw.body)  # a repeated key or a body too deep: ValueError
            except ValueError:
                return None
            return data if isinstance(data, dict) else None


def parse(raw: RawBlock) -> tuple[Values | None, str]:
    """The block's declared keys, case-folded, each with its values as text
    (`frontmatter.property_text`: a date in ISO 8601, a number without an exponent): a
    list's elements for a `multi` field, else its first, or the one scalar. (None,
    `block_malformed`) for a body past BLOCK_BYTES_MAX bytes, one that does not parse in
    the rule's format, a root that is no mapping, a declared key given twice and a
    declared key whose value is neither a scalar nor a list of scalars. A key the rule
    does not declare is left out unread: a `kv` line of one makes no block malformed,
    while a YAML or JSON body parses whole, so a repeated key anywhere in it does, as do
    a YAML anchor and YAML nesting past BLOCK_YAML_DEPTH."""
    if len(raw.body) > BLOCK_BYTES_MAX or len(raw.body.encode()) > BLOCK_BYTES_MAX:
        return None, MALFORMED
    data = _mapping(raw)
    if data is None:
        return None, MALFORMED
    fields = raw.rule.fields
    out: Values = {}
    for key, value in data.items():
        folded = str(key).casefold()
        if (fdef := fields.get(folded)) is None:
            continue
        if folded in out:
            return None, MALFORMED
        texts: list[str] = []
        for v in value if isinstance(value, list) else [value]:
            if v is None:
                continue
            if (t := property_text(v)) is None:
                return None, MALFORMED
            texts.append(t)
        out[folded] = tuple(texts if fdef.multi else texts[:1])
    return out, ""


def author_of(start: int, turn_map: TurnMap | None, item_author: str) -> tuple[AuthorKey, ...]:
    """Every key the author of the text at `start` is known by, case-folded, the name
    first: the turn that holds it, by its participant's name, email, store id and upstream
    id (by its speaker label when it names no participant); without a turn there, the
    item's own author by name. () when none is known."""
    turns = turn_map.overlapping(start, start + 1) if turn_map is not None else ()
    keys: tuple[AuthorKey, ...] = (("name", item_author),)
    if turns:
        t = turns[0]
        assert turn_map is not None  # a turn was found in it
        keys = (("name", t.speaker),)
        if 0 <= t.speaker_ref < len(turn_map.participants):
            p = turn_map.participants[t.speaker_ref]
            keys = (("name", p.name), ("email", p.email), ("id", p.store_id), ("id", p.upstream_id))
    return tuple(dict.fromkeys((kind, f) for kind, value in keys if (f := value.casefold())))


def listed_key(entry: str) -> AuthorKey:
    """The key a rule's `authors` entry lists, case-folded: `name:<display name>` a name,
    any other entry holding `@` an email, the rest a user id. Kinds never cross, so a
    display name shown as another account's email or id matches neither."""
    folded = entry.strip().casefold()
    if folded.startswith(NAME_ENTRY):
        return "name", folded.removeprefix(NAME_ENTRY).strip()
    return ("email" if "@" in folded else "id"), folded


def shown_author(keys: Sequence[AuthorKey]) -> str:
    """The author a block's facets explain and a preview shows: its name, else its user
    id, the first that holds no contact, so an email stays in the trust match alone; ''
    for none."""
    return next((v for kind, v in keys if kind != "email" and not holds_contact(v)), "")


def _in_hidden(text: str, raw: RawBlock, hidden: Sequence[hidden_text.HiddenSpan]) -> bool:
    """Whether a block overlaps a passage the text hides. A block written as an HTML
    comment is hidden by its form and read all the same, but only when no other passage
    overlaps it: one in hidden text is not read. The stored spans merge overlapping
    passages into one named by a held secret's placeholder among them, else by the first
    (`hidden_text.merged`), so the comment exempts only a comment passage that lies within
    the block."""
    comment = text.startswith(OPEN, raw.start)

    def its_form(s: hidden_text.HiddenSpan) -> bool:
        return (
            comment and s.reason == hidden_text.COMMENT and raw.start <= s.start < s.end <= raw.end
        )

    return any(s.start < raw.end and raw.start < s.end and not its_form(s) for s in hidden)


def evaluate(
    text: str,
    rules: Sequence[BlockRule],
    turn_map: TurnMap | None,
    item_author: str,
    hidden: Sequence[hidden_text.HiddenSpan] = (),
) -> Evaluated:
    """The blocks of `rules` in `text` (`scan`, `parse`), each checked against its rule's
    required keys (one with only empty values is missing) and allowed values and its
    author against the rule's `authors`, each entry against the author's key of its kind
    (`listed_key`). A block in one of the `hidden` passages is not read, unless it is
    written as an HTML comment and that passage is its own comment (`_in_hidden`)."""
    if not rules:
        return Evaluated()
    raws, past = scan(text, rules)
    counts: Counter[str] = Counter()
    if past:
        counts["block_scan_capped"] += past
    outcomes: list[BlockOutcome] = []
    issues: list[tuple[str, str]] = []
    listed = {r.id: frozenset(map(listed_key, r.authors)) for r in rules}
    for raw in raws:
        if hidden and _in_hidden(text, raw, hidden):
            continue
        values, err = parse(raw)
        keys = author_of(raw.start, turn_map, item_author)
        author = shown_author(keys)
        rule = raw.rule
        state: BlockState
        if values is None:
            state, reason, values = "malformed", err, {}
        elif any(not any(values.get(k, ())) for k in rule.required):  # absent or empty
            state, reason = "invalid", MISSING_REQUIRED
        elif any(v not in allowed for k, allowed in rule.enums.items() for v in values.get(k, ())):
            state, reason = "invalid", INVALID_ENUM
        else:
            state, reason = "valid", ""
        by = tuple(value for kind, value in keys if (kind, value) in listed[rule.id])
        o = BlockOutcome(rule, raw.start, raw.end, author, by, values, state, reason)
        outcomes.append(o)
        if state != "valid":
            counts["block_malformed" if state == "malformed" else "block_invalid"] += 1
            issues.append((rule.id, reason))
    facet_blocks: dict[str, BlockOutcome] = {}
    link_blocks: dict[str, BlockOutcome] = {}
    for rule in rules:
        valid = [o for o in outcomes if o.rule.id == rule.id and o.state == "valid"]
        by_listed = [o for o in valid if o.trusted]
        if untrusted := len(valid) - len(by_listed):
            counts[UNTRUSTED] += untrusted
            issues += [(rule.id, UNTRUSTED)] * untrusted
        if by_listed:
            facet_blocks[rule.id] = link_blocks[rule.id] = by_listed[-1]
        elif valid:
            link_blocks[rule.id] = valid[-1]
    return Evaluated(facet_blocks, link_blocks, dict(counts), tuple(issues), tuple(outcomes))


# ---- block links ----


def _authority(inp: DeriveInput, block: BlockOutcome, key: str) -> tuple[Authority, str]:
    """Strong, with the trust entry's id, only for a listed author whom an entry names
    under one of the keys the rule lists them by; a lead otherwise."""
    if block.trusted:
        policy = inp.profile.profile.trust
        rule = f"{ORIGIN_PREFIX}{block.rule.id}"
        for author in block.listed_keys:
            origin = trust_policy.origin_of(inp, rule=rule, field=key, author=author)
            authority, entry = trust_policy.decide(policy, origin)
            if authority is Authority.STRONG:
                return authority, entry
    return Authority.LEAD, ""


def block_links(inp: DeriveInput) -> Contribution:
    """The `blocks` contributor: each block rule's counted block (`link_blocks`) states,
    for each key whose field declares a link, a `declared` link to each identifier its
    extractor accepts in the key's values, under the field's relation. A link is strong
    only when the block's author is listed and a trust entry names it; every other link
    caps its authority at lead (`ceiling`), so a strong relation does not lift it. With
    the item's block counts and the blocks it ignored; no link while `link_edges` is
    off. It reads the compiled extractors its input carries and no cache."""
    ev = inp.blocks
    if ev is None:
        return Contribution()
    counts: Counter[str] = Counter(ev.counts)
    p = inp.profile.profile
    links: list[LinkAssertion] = []
    extractors = {e.id: e for e in inp.extractors}
    if p.link_edges and ev.link_blocks and extractors:
        facts = extraction.item_facts(inp, inp.container or extraction.NO_CONTAINER)
        ctx = reference_rules.MatchContext(
            container=facts.container, highest_known=facts.highest_known
        )
        for block_id, block in ev.link_blocks.items():
            rule = block.rule
            for key, fdef in rule.fields.items():
                if fdef.link is None or (ce := extractors.get(fdef.link.extractor)) is None:
                    continue
                if not (values := block.values.get(key)):
                    continue
                try:
                    asserter = block_asserter(inp.item.source_name, block_id, rule.version)
                except ValueError:  # an item with no source key: nothing of its can be retracted
                    counts["asserter_invalid"] += 1
                    continue
                authority, entry = _authority(inp, block, key)
                for value in values:
                    budget = reference_rules.Budget(_LINKS_PER_VALUE, _SCAN_PER_VALUE)
                    prepared = reference_rules.prepare(value)
                    r = reference_rules.match(ce.compiled, prepared, ctx, budget)
                    counts.update({k: n for k in reference_rules.DROPS if (n := r.counts[k])})
                    for m in r.matches:
                        if not m.address:
                            continue
                        if holds_contact(m.address):
                            counts["contact_dropped"] += 1
                            continue
                        if not p.person_edges and is_person_address(m.address):
                            counts["person_edges_off"] += 1
                            continue
                        links.append(
                            LinkAssertion(
                                relation=fdef.link.relation,
                                from_address=inp.owner_address,
                                to_address=m.address,
                                basis=Basis.DECLARED,
                                authority=authority,
                                asserter=asserter,
                                authority_rule=entry,
                                ceiling="" if entry else "lead",
                            )
                        )
    return Contribution(links=tuple(links), counts=dict(counts), block_issues=ev.issues, blocks=ev)


# ---- boilerplate ----


@dataclass(frozen=True, slots=True)
class Stripped:
    """A text with its boilerplate removed: the spans removed from the original as
    (start, end, rule id), sorted and apart; `stripped_by`, each rule that removed
    something (`source_profile.strip_entry`); the pattern matches left past
    STRIP_MATCHES_MAX."""

    text: str
    removed: tuple[tuple[int, int, str], ...] = ()
    stripped_by: tuple[str, ...] = ()
    capped: int = 0


def _heading_spans(text: str, sections: Sequence[Section], heading: str) -> list[tuple[int, int]]:
    """The span of each section whose heading is `heading` (any case and spacing), from
    its heading's line to the end of the last deeper section under it."""
    wanted = norm_heading(heading)
    spans: list[tuple[int, int]] = []
    i, n = 0, len(sections)
    while i < n:
        s = sections[i]
        i += 1
        if s.path and norm_heading(s.path[-1]) == wanted:
            while i < n and sections[i].depth > s.depth:
                i += 1
            spans.append((heading_start(text, s.start), min(sections[i - 1].end, len(text))))
    return spans


def _cuts(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """What a span removes: all of it, or all of it but its last newline when removing
    it whole would join two lines. Either part may be empty, and is then left out."""
    joins = start > 0 and text[start - 1] != "\n" and end < len(text) and text[end] != "\n"
    if joins and (last := text.rfind("\n", start, end)) >= 0:
        return [(a, b) for a, b in ((start, last), (last + 1, end)) if a < b]
    return [(start, end)]


def strip(text: str, rules: Sequence[BoilerplateRule], compiled: Mapping[str, Any]) -> Stripped:
    """`text` without what `rules` strip: each section whose heading a `heading` rule
    names (any case and spacing), with the deeper sections under it, and each match of a
    `pattern` rule (`compiled`, by rule id; a rule missing there strips nothing), at most
    STRIP_MATCHES_MAX of each. The patterns read the text with each lone surrogate as
    `?`, one character for one, since RE2 reads UTF-8. The spans are merged, and one that
    would join two lines keeps one newline. Linear in the text besides the patterns,
    which RE2 runs in linear time."""
    spans: list[tuple[int, int, str]] = []
    capped = 0
    sections: list[Section] | None = None
    scanned: str | None = None
    for r in rules:
        if r.heading is not None:
            if sections is None:
                sections = detect_sections(text)
            spans += [(s, e, r.id) for s, e in _heading_spans(text, sections, r.heading)]
        elif (pattern := compiled.get(r.id)) is not None:
            if scanned is None:
                scanned = as_valid_unicode(text)
            taken = 0
            for m in pattern.finditer(scanned):
                if m.end() == m.start():
                    continue
                if taken == STRIP_MATCHES_MAX:
                    capped += 1
                    continue
                spans.append((m.start(), m.end(), r.id))
                taken += 1
    if not spans:
        return Stripped(text, capped=capped)
    spans.sort()
    # Each merged span: its start, its end, the first rule's id and every rule's.
    merged: list[tuple[int, int, str, set[str]]] = []
    for start, end, rule_id in spans:
        if merged and start <= merged[-1][1]:
            s, e, first, ids = merged[-1]
            ids.add(rule_id)
            merged[-1] = (s, max(e, end), first, ids)
        else:
            merged.append((start, end, rule_id, {rule_id}))
    removed: list[tuple[int, int, str]] = []
    by: set[str] = set()
    for s, e, first, ids in merged:
        if cuts := _cuts(text, s, e):
            removed += [(a, b, first) for a, b in cuts]
            by |= ids
    pieces, at = [], 0
    for s, e, _ in removed:
        pieces.append(text[at:s])
        at = e
    pieces.append(text[at:])
    entries = tuple(strip_entry(r) for r in rules if r.id in by)
    return Stripped("".join(pieces), tuple(removed), entries, capped)


def remapper(removed: Sequence[tuple[int, int, str]]) -> Callable[[int], int]:
    """Where an offset of the original text falls in the stripped one: past every span
    removed before it, and at the start of one that holds it. Each call is a bisection."""
    starts = [s for s, _, _ in removed]
    before = [0, *accumulate(e - s for s, e, _ in removed)]

    def at(offset: int) -> int:
        i = bisect_right(starts, offset)
        if not i:
            return offset
        s, e, _ = removed[i - 1]
        return offset - before[i - 1] - (min(e, offset) - s)

    return at


def remap_marks(
    marks: HiddenMarks | None, removed: Sequence[tuple[int, int, str]], text: str
) -> HiddenMarks | None:
    """The hidden passages of the original on the stripped `text`: each span clipped to
    the kept text, one left empty dropped, each passage hashed again."""
    if marks is None or not removed:
        return marks
    at = remapper(removed)
    spans = [
        replace(s, start=a, end=b) for s in marks.spans if (a := at(s.start)) < (b := at(s.end))
    ]
    return HiddenMarks(hidden_text.merged(text, spans), marks.checked)


def remap_turns(tm: TurnMap | None, removed: Sequence[tuple[int, int, str]]) -> TurnMap | None:
    """The turn map of the original on the stripped text: each turn's and low-confidence
    span clipped to the kept text, a turn left empty dropped and the turns numbered
    again (index + 1)."""
    if tm is None or not removed:
        return tm
    at = remapper(removed)
    turns: list[Turn] = []
    for t in tm.turns:
        if (start := at(t.char_start)) < (end := at(t.char_end)):
            turns.append(replace(t, turn_id=len(turns) + 1, char_start=start, char_end=end))
    low = tuple(
        (a, b, score, ms)
        for start, end, score, ms in tm.low_confidence
        if (a := at(start)) < (b := at(end))
    )
    return replace(tm, turns=tuple(turns), low_confidence=low)
