"""Field classes: a facet field may declare a class, and its values read `masked` to a
caller whose access to the namespace does not include the class
(docs/architecture/sharing.md, Field classes).

A class is one of the built-in `contact`, `customer_id` and `security_posture`, or a custom
one the deployment defines (`field_classes_custom`). A grant lists the classes its subject
reads unmasked; a namespace admin reads every class. A field declared with a class on any
source of a namespace is classed in the whole namespace. This module holds the names, what
a caller holds, the declarations of an org, the masking of one read and the text form of a
masked value. Pure: no I/O.
"""

from __future__ import annotations

import enum
import functools
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from operator import itemgetter
from typing import Final

from server.core.errors import ValidationError
from server.core.word_edges import INSIDE_A_WORD, UNSPACED, inside_a_written_word

# What a value reads as to a caller who may not see its class.
MASKED: Final = "masked"
BUILTIN: Final = frozenset({"contact", "customer_id", "security_posture"})
CLASS_PATTERN: Final = r"^[a-z][a-z0-9_]{0,63}$"
CLASS_RE: Final = re.compile(CLASS_PATTERN)
CUSTOM_MAX: Final = 64  # not a setting: the bound of field_classes_custom itself
MAX_GRANT_CLASSES: Final = 32  # not a setting: the classes one grant lists
# not a setting: a value shorter than this masks its own cell and never the text around it,
# where it would replace parts of ordinary words
MIN_TERM_CHARS: Final = 3
# not a setting: the longest value a stored record holds (an attribute of an entity
# record; a facet value is shorter), so a text of a stored item reads whole by it only
# where it holds a form of a value that a normal form, or the `⟨U+XXXX⟩` written for a
# character drawn as nothing, made longer than this
SCANNED_SPELLING_CHARS_MAX: Final = 1_024
# schemas/migrations/393_grant_field_classes.sql: no class is written until every live
# replica runs it, so no older build drops or serves one.
FIELD_CLASSES_MIGRATION: Final = 393
# The prefix of a person facet value, and the scheme of an address value.
_PERSON: Final = "entity:person/"
_ENTITY: Final = "entity:"
# A heading line of a text: one to six `#` and a blank or a tab, after any blanks, tabs
# and `>` (the file hook indents the section text it prints, and an unfurled page is
# quoted). A text rendered from a file's blocks writes each heading in such a line as it
# is cleaned.
_HEADING_LINE: Final = re.compile(r"^[ \t>]*#{1,6}[ \t].*", re.MULTILINE)


def defined() -> frozenset[str]:
    """Every class this deployment defines: the built-in ones and `field_classes_custom`,
    read at each call, as an override reaches the next read."""
    from server.settings import settings  # the catalog imports this module

    return _with_custom(settings.field_classes_custom)


@functools.lru_cache(maxsize=4)
def _with_custom(custom: str) -> frozenset[str]:
    """The built-in classes and the comma-separated `custom` ones, parsed once per value:
    every masked read and every write that names a class reads them."""
    return BUILTIN | {s for s in (n.strip() for n in custom.split(",")) if s}


def check_defined(classes: Iterable[str], *, field: str) -> tuple[str, ...]:
    """The classes, deduplicated and sorted; 422 `field_class_undefined` naming the first
    one the deployment does not define, and the defined ones."""
    wanted = sorted(set(classes))
    known = defined()
    for c in wanted:
        if c not in known:
            listed = sorted(known)
            raise ValidationError(
                f'field class "{c}" is not defined in this deployment; defined classes: '
                f"{', '.join(listed)}. An operator adds a custom class with "
                "field_classes_custom.",
                reason="field_class_undefined",
                field=field,
                defined=listed,
            )
    return tuple(wanted)


@dataclass(frozen=True, slots=True)
class Held:
    """The classes a caller reads unmasked on one namespace: every one, or those listed."""

    every: bool
    classes: frozenset[str] = frozenset()

    def sees(self, cls: str) -> bool:
        return self.every or cls in self.classes

    def meet(self, other: Held) -> Held:
        """What a read that answers both parties may show: the classes both see."""
        if self.every:
            return other
        if other.every:
            return self
        return Held(False, self.classes & other.classes)


EVERY: Final = Held(True)


@dataclass(frozen=True, slots=True)
class Declaration:
    """One field declared with a class: in `namespace`, a source's registration namespace,
    by `origin`, `facet:<source name>/<rule id>` (`facet_origin`)."""

    namespace: str
    name: str
    cls: str
    origin: str


def facet_origin(source: str, rule_id: str = "") -> str:
    """The origin of source `source`'s facet rule `rule_id`; with no rule id, the prefix
    the origin of each of the source's rules starts with."""
    return f"facet:{source}/{rule_id}"


def origin_source(origin: str) -> str:
    """The source a facet rule's origin names: neither a source name nor a rule id holds
    a `/`."""
    return origin.removeprefix("facet:").rpartition("/")[0]


@dataclass(frozen=True, slots=True)
class OrgClasses:
    """An org's declarations: per declaring namespace, each name's classes (normally one),
    and every origin of each (namespace, name, class), sorted."""

    by_namespace: Mapping[str, Mapping[str, frozenset[str]]] = field(default_factory=dict)
    origins: Mapping[tuple[str, str, str], tuple[str, ...]] = field(default_factory=dict)

    @classmethod
    def build(cls, decls: Iterable[Declaration]) -> OrgClasses:
        names: dict[str, dict[str, set[str]]] = {}
        origins: dict[tuple[str, str, str], dict[str, None]] = {}
        for d in sorted(decls, key=lambda d: (d.namespace, d.name, d.cls, d.origin)):
            names.setdefault(d.namespace, {}).setdefault(d.name, set()).add(d.cls)
            origins.setdefault((d.namespace, d.name, d.cls), {})[d.origin] = None
        return cls(
            {ns: {n: frozenset(c) for n, c in by.items()} for ns, by in names.items()},
            {k: tuple(v) for k, v in origins.items()},
        )

    def of(self, namespace: str) -> Mapping[str, frozenset[str]]:
        return self.by_namespace.get(namespace, {})

    def conflicts(
        self, adding: Sequence[Declaration], *, replacing: str
    ) -> list[tuple[Declaration, str, str]]:
        """Each declaration of `adding` whose name its namespace already holds under another
        class from an origin that does not start with `replacing` (the rows the write
        replaces), with that class and the first such origin. A class some other origin
        still declares conflicts however many of its origins the write replaces."""
        out = []
        for d in adding:
            for other in sorted(self.of(d.namespace).get(d.name, frozenset()) - {d.cls}):
                kept = [
                    o
                    for o in self.origins[(d.namespace, d.name, other)]
                    if not o.startswith(replacing)
                ]
                if kept:
                    out.append((d, other, kept[0]))
                    break
        return out


@dataclass(frozen=True, slots=True)
class Masking:
    """One read's hidden names: per storage namespace, each name the caller may not see,
    with the first class (sorted) it lacks. `unverified` holds the storage namespaces among
    them whose classes were read while a role they rest on could not be: a name may be
    hidden there that the request reads, never the reverse."""

    hidden: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    unverified: frozenset[str] = frozenset()

    def empty(self) -> bool:
        return not any(self.hidden.values())

    def names(self, storage_ns: str) -> Mapping[str, str]:
        return self.hidden.get(storage_ns, {})

    def pairs(self) -> list[tuple[str, str]]:
        """Every (storage namespace, name) hidden, sorted, for a statement's parameter."""
        return sorted((ns, n) for ns, names in self.hidden.items() for n in names)


NO_MASKING: Final = Masking()


def hidden_names(declared: Mapping[str, frozenset[str]], held: Held) -> dict[str, str]:
    """Each declared name some class of which `held` does not see, with that class: a
    name declared under two classes is hidden unless the caller sees both."""
    out = {}
    for name, classes in declared.items():
        lacking = sorted(c for c in classes if not held.sees(c))
        if lacking:
            out[name] = lacking[0]
    return out


def text_terms(value_type: str, value: str) -> tuple[str, ...]:
    """The spellings of one stored facet value to look for in served text: the value; for
    a person also the principal after `entity:person/`, for an address the key after the
    last `/`. A datetime, duration or boolean gives none, and a spelling shorter than
    MIN_TERM_CHARS or holding a line break is left out."""
    if value_type in ("datetime", "duration", "boolean"):
        return ()
    spellings = [value]
    if value_type == "person" and value.startswith(_PERSON):
        spellings.append(value[len(_PERSON) :])
    elif value_type == "address" and value.startswith(_ENTITY) and "/" in value:
        spellings.append(value.rsplit("/", 1)[1])
    return tuple(
        dict.fromkeys(
            s for s in spellings if len(s) >= MIN_TERM_CHARS and "\n" not in s and "\r" not in s
        )
    )


class Cut(enum.Flag):
    """The sides on which a text was cut out of a longer one (a chunk, a page, an excerpt,
    a long grep line): it may begin or end inside a value there."""

    NONE = 0
    START = enum.auto()
    END = enum.auto()
    BOTH = START | END


def _lower(text: str) -> str:
    """`text` in lower case, one character for each of its own, so an offset into either
    is an offset into the other: `str.lower` makes two of a dotted capital I, which a
    case-blind match reads as its first."""
    lowered = text.lower()
    return lowered if len(lowered) == len(text) else "".join(c.lower()[0] for c in text)


@dataclass(frozen=True, slots=True)
class MaskedText:
    """A text with each hidden spelling replaced by MASKED: the text, the ranges of the
    original it replaced, in order and sharing no character, and the classes of the
    values that widened them (`_merged`)."""

    text: str
    cuts: tuple[tuple[int, int], ...] = ()
    classes: frozenset[str] = frozenset()

    def at(self, offset: int, *, end: bool = False) -> int:
        """Where `offset` of the original falls in `text`; inside a replaced range, at the
        start of its MASKED, or past it for an `end`."""
        moved = 0
        for start, stop in self.cuts:
            if offset <= start:
                break
            if offset < stop:
                return start + moved + (len(MASKED) if end else 0)
            moved += len(MASKED) - (stop - start)
        return offset + moved


@dataclass(frozen=True, slots=True)
class Terms:
    """The spellings to replace in one item's text, in lower case (`_lower`), each with
    its class. A non-empty `whole` replaces every text whole, counted under those classes:
    the item's values could not all be read."""

    spellings: Mapping[str, str] = field(default_factory=dict)
    whole: frozenset[str] = frozenset()

    @classmethod
    def of(cls, pairs: Iterable[tuple[str, str]]) -> Terms:
        """From (class, spelling) pairs; the first class a spelling comes with counts."""
        spellings: dict[str, str] = {}
        for c, s in pairs:
            spellings.setdefault(_lower(s), c)
        return cls(spellings)

    @classmethod
    def every(cls, classes: Iterable[str]) -> Terms:
        return cls(whole=frozenset(classes))

    def __bool__(self) -> bool:
        """Whether masking may change a text: the item holds a spelling, or reads whole."""
        return bool(self.spellings or self.whole)

    def mask(self, text: str, *, cut: Cut = Cut.NONE, cleaned: bool = False) -> MaskedText:
        """`text` with each whole-word occurrence of a spelling, in any case, replaced, and
        on each side `cut` names the fragment of a spelling the text begins or ends with
        there. A spelling stands on whole words by the rule of `server.core.word_edges`,
        the one a quote of a citation check is matched by: neither of its ends is inside
        a word. A whole value (a title, a tag, a cell) has no cut side, so a short word
        that happens to start or end a value is left in it. `cleaned` for a text that
        spells headings as they are cleaned, where a letter can stand beside a value: no
        word edge is required of a spelling or of a fragment. In any other text each
        heading line (`_HEADING_LINE`: one to six `#` and a blank or a tab, after any
        blanks, tabs and `>`) is read once more as a `cleaned` text, with the side of `cut`
        it begins or ends the text on, as a text rendered from a file's blocks writes each
        heading in such a line as it is cleaned (`_in_heading_lines`). Each range replaced
        is widened on each side while that end is inside a word as written (`_in_words`,
        `_edges`): in a `cleaned` text over each word a spelling or a fragment stands in,
        and in any text, where a combining mark or a character drawn as nothing that is
        written between the letters of a word (`server.core.word_edges`) stands on one side
        of the end and a word character or another of them on the other, over the letters,
        digits, underscores, marks and such characters of that word. Occurrences and
        fragments that share a character are replaced as one range (`_merged`). A text that
        holds a spelling longer than SCANNED_SPELLING_CHARS_MAX, or one that is not
        `cleaned` and holds a spelling and more characters of scripts written without
        spaces between words than can be set aside, is replaced whole (`_occurrences`)."""
        cuts = self.replaced(text, cut=cut, cleaned=cleaned)
        if not cuts:
            return MaskedText(text)
        parts, at = [], 0
        for start, stop, _ in cuts:
            parts += [text[at:start], MASKED]
            at = stop
        parts.append(text[at:])
        return MaskedText(
            "".join(parts),
            tuple((start, stop) for start, stop, _ in cuts),
            frozenset(c for _, _, classes in cuts for c in classes),
        )

    def replaced(
        self, text: str, *, cut: Cut = Cut.NONE, cleaned: bool = False
    ) -> list[tuple[int, int, frozenset[str]]]:
        """The ranges of `text` that `mask` replaces under the same `cut` and `cleaned`,
        those its heading lines hold among them (`_in_heading_lines`), in order and
        sharing no character, each with the classes of the values that widened it
        (`_merged`): for a reader that replaces only a part of a range."""
        if not text:
            return []
        if self.whole:
            return [(0, len(text), self.whole)]
        if not self.spellings:
            return []
        lowered = _lower(text)
        found = self._occurrences(text, lowered, cleaned=cleaned)
        if not cleaned:
            found += self._in_heading_lines(text, lowered, cut)
        if cut:
            found += self._edges(text, lowered, cut, cleaned=cleaned)
        return _merged(found)

    def _in_heading_lines(self, text: str, lowered: str, cut: Cut) -> list[tuple[int, int, str]]:
        """The ranges of `text` its heading lines hold (`_HEADING_LINE`), each line read
        as a text that spells cleaned headings, with the side of `cut` the line begins or
        ends the text on. The text is scanned once as such a text, with the spellings the
        whole text holds, and the ranges that start in a heading line are kept
        (`_heading_lines`): a spelling holds no line break (`text_terms`) and no word is
        written across one, so a range stands in one line, and the read costs one more
        scan of the text, however many heading lines it holds."""
        if "#" not in text:
            return []
        heading = _heading_lines(text)
        found = [r for r in self._occurrences(text, lowered, cleaned=True) if heading(r[0])]
        for side, at in ((Cut.START, 0), (Cut.END, text.rfind("\n") + 1)):
            line = _HEADING_LINE.match(text, at) if cut & side else None
            if line:
                start, stop = line.span()
                ranges = self._edges(text[start:stop], lowered[start:stop], side, cleaned=True)
                found += [(start + a, start + b, cls) for a, b, cls in ranges]
        return found

    def _occurrences(
        self, text: str, lowered: str, *, cleaned: bool = False
    ) -> list[tuple[int, int, str]]:
        """The whole-word occurrences of the spellings in `text`, in any case, each
        widened over the word as written (`_in_words`), as (start, stop, class) in text
        order. The spellings the text holds go in one alternation, longest first, inside a
        lookahead: a lookahead takes no character, so the scan tries every start and finds
        at each the longest. Neither end of an occurrence is inside a word
        (`server.core.word_edges`): the pattern refuses an end with a word character on
        both sides of it, so an end of a spelling that is no word character needs no word
        edge. The characters of scripts written without spaces between words that the text
        holds are set aside, in the text and in the spellings (`_set_aside`), so the
        pattern reads each as no word character. A `cleaned` text is scanned as it stands
        by the alternation alone, so an occurrence is found wherever its characters stand.
        A text that holds a spelling longer than SCANNED_SPELLING_CHARS_MAX, or one that
        is not `cleaned` and holds a spelling and more such characters than can be set
        aside, is answered as one range, the whole text under the class of the longest
        spelling it holds, and no pattern is compiled. Neither pattern holds a repeat, so
        a start costs at most the summed length of the spellings scanned, each at most
        SCANNED_SPELLING_CHARS_MAX, and the scan at most the text's length times that sum.
        A pattern is compiled through `re.compile`, so it stays, spellings included, with
        each character set aside as the character it was set aside to, in the
        interpreter's bounded pattern cache of the process until newer patterns displace
        it."""
        present = sorted((s for s in self.spellings if s in lowered), key=lambda s: (-len(s), s))
        if not present:
            return []
        whole = [(0, len(text), self.spellings[present[0]])]
        if len(present[0]) > SCANNED_SPELLING_CHARS_MAX:
            return whole
        if cleaned:
            pattern = re.compile(f"(?=((?:{'|'.join(map(re.escape, present))})))", re.IGNORECASE)
            return self._in_words(text, lowered, present, pattern.finditer(text))
        aside = _set_aside(text, present)
        if aside is None:
            return whole
        scanned, sought = text, present
        if aside:
            scanned, sought = text.translate(aside), [s.translate(aside) for s in present]
        pattern = re.compile(
            f"{_WORD_EDGE}(?=((?:{'|'.join(map(re.escape, sought))}){_WORD_EDGE}))",
            re.IGNORECASE,
        )
        return self._in_words(text, lowered, present, pattern.finditer(scanned))

    def _in_words(
        self, text: str, lowered: str, present: Sequence[str], matches: Iterable[re.Match[str]]
    ) -> list[tuple[int, int, str]]:
        """The occurrences `matches` found, in text order, of `present`, the spellings
        `text` holds, longest first, each in any case and widened on each side while
        that end is inside a word as written (`_written`), as (start, stop, class) in
        text order, the class read from the occurrence's own characters. An occurrence
        found by whole words ends at a word edge, so it is widened only where a
        combining mark or a character drawn as nothing that is written between the
        letters of a word (`server.core.word_edges`) stands on one side of that end and
        a word character or another of them on the other, and then over the letters,
        digits, underscores, marks and such characters of that word; one found in a text
        that spells headings as they are cleaned is widened over each word it stands in.
        An occurrence that ends inside the range widened last adds none, and one that
        starts inside it is widened at its stop alone, as the two are replaced as one
        range (`_merged`): no character is widened over twice, so the widening costs
        time linear in the text."""
        inside = _written(text)
        found: list[tuple[int, int, str]] = []
        reached = 0
        for m in matches:
            start, stop = m.span(1)
            if stop <= reached:
                continue
            cls = self.spellings.get(lowered[start:stop], self.spellings[present[0]])
            while start >= reached and inside.match(text, start):
                start -= 1
            while inside.match(text, stop):
                stop += 1
            found.append((start, stop, cls))
            reached = stop
        return found

    def _edges(
        self, text: str, lowered: str, cut: Cut, *, cleaned: bool = False
    ) -> list[tuple[int, int, str]]:
        """On each side `cut` names, the longest fragment of a spelling the text begins or
        ends with there, as (start, stop, class), at most one a side; on a tie, the first
        spelling's class. In a `cleaned` text a fragment may meet the text inside a word.
        In every text the range of a fragment is widened while the end it meets the text
        at is inside a word as written (`_written`): in a `cleaned` text over the word the
        fragment stands in, and in any text, where a combining mark or a character drawn
        as nothing that is written between the letters of a word
        (`server.core.word_edges`) stands on one side of that end and a word character or
        another of them on the other, over the letters, digits, underscores, marks and
        such characters of that word. Each spelling is scanned once a side, so a window
        costs time linear in the item's spellings, and a whole value none."""
        n = len(text)
        found = []
        if cut & Cut.START:
            q, c = max(
                (
                    (_ending_at_start(s, text, lowered, cleaned=cleaned), c)
                    for s, c in self.spellings.items()
                ),
                key=itemgetter(0),
            )
            if q:
                inside = _written(text)
                while inside.match(text, q):
                    q += 1
                found.append((0, q, c))
        if cut & Cut.END:
            p, c = min(
                (
                    (_starting_at_end(s, text, lowered, cleaned=cleaned), c)
                    for s, c in self.spellings.items()
                ),
                key=itemgetter(0),
            )
            if p < n:
                inside = _written(text)
                while inside.match(text, p):
                    p -= 1
                found.append((p, n, c))
        return found


def _heading_lines(text: str) -> Callable[[int], bool]:
    """Whether an offset of `text` is in a heading line (`_HEADING_LINE`), for offsets
    asked in text order. The start of an offset's line is sought back to the offset asked
    before it, so the characters between two offsets are read once, however long a line
    is and however many offsets it holds."""
    heading, asked = _HEADING_LINE.match(text) is not None, 0

    def holds(offset: int) -> bool:
        nonlocal heading, asked
        line = text.rfind("\n", asked, offset) + 1
        if line:
            heading = _HEADING_LINE.match(text, line) is not None
        asked = offset
        return heading

    return holds


def _written(text: str) -> re.Pattern[str]:
    """The test of a place inside a word as written (`server.core.word_edges`), for
    widening a range of `text`: a combining mark, and a character drawn as nothing that is
    written between the letters of a word, counts with the letters beside it. An ASCII
    text holds neither and is read by the word edge itself, so the wider pattern is built
    only by a process that serves a text past ASCII."""
    return INSIDE_A_WORD if text.isascii() else inside_a_written_word()


# A place that is not inside a word, as the text of a pattern for a text whose characters
# of scripts written without spaces between words are set aside (`_set_aside`).
_WORD_EDGE: Final = r"(?!(?<=\w)(?=\w))"
# Every private-use code point, 137,468 of them: none is a word character of a pattern,
# and none has another case.
_PRIVATE_USE: Final = (range(0xE000, 0xF900), range(0xF0000, 0xFFFFE), range(0x100000, 0x10FFFE))


def _set_aside(text: str, spellings: Sequence[str]) -> dict[int, int] | None:
    """The table that rewrites, one character for one, each character of a script written
    without spaces between words that `text` holds to a private-use character `text` does
    not hold, so a pattern reads a place beside it as not inside a word and an offset
    into the rewritten text is an offset into `text`. Empty for a text that holds no such
    character; None for a text that holds more of them than there are private-use
    characters it does not hold. The characters of `spellings` take the first free ones,
    in code point order, so the texts of an item that hold the same spellings and no
    private-use character compile one pattern."""
    if text.isascii():
        return {}
    held, sought = set(text), set("".join(spellings))
    letters = sorted((c for c in held if UNSPACED.match(c)), key=lambda c: (c not in sought, c))
    free = (p for block in _PRIVATE_USE for p in block if chr(p) not in held)
    table = dict(zip(map(ord, letters), free, strict=False))
    return table if len(table) == len(letters) else None


def _merged(found: Iterable[tuple[int, int, str]]) -> list[tuple[int, int, frozenset[str]]]:
    """The ranges of `found` (start, stop, class) in text order, those that share a
    character joined into one, each with the classes of the values that widened it: the
    first of the range and each later one that ends after the range ended so far. A value
    that lies inside what is already replaced adds no class, and two ranges that only
    touch stay two. At one start the longer range comes first, and of two of one extent
    the one `found` lists first (an occurrence before a fragment) gives the class."""
    out: list[tuple[int, int, frozenset[str]]] = []
    for start, stop, cls in sorted(found, key=lambda r: (r[0], -r[1])):
        if not out or start >= out[-1][1]:
            out.append((start, stop, frozenset({cls})))
        elif stop > out[-1][1]:
            out[-1] = (out[-1][0], stop, out[-1][2] | {cls})
    return out


def _ending_at_start(s: str, text: str, lowered: str, *, cleaned: bool = False) -> int:
    """The length of the longest fragment that ends the spelling `s` and begins `text`
    (`lowered`): at least MIN_TERM_CHARS and shorter than `s`, ending at a place of `text`
    that is not inside a word (`server.core.word_edges`), or at any place of a `cleaned`
    text; 0 for none. A fragment starts with the text's first characters, so each place
    `s` holds them is one candidate, found in one scan of `s`."""
    head = lowered[:MIN_TERM_CHARS]
    p = s.find(head, max(1, len(s) - len(text)))
    while p != -1 and len(s) - p >= MIN_TERM_CHARS:
        q = len(s) - p
        if (cleaned or not INSIDE_A_WORD.match(text, q)) and lowered.startswith(s[p:]):
            return q
        p = s.find(head, p + 1)
    return 0


def _starting_at_end(s: str, text: str, lowered: str, *, cleaned: bool = False) -> int:
    """Where the longest fragment that begins the spelling `s` and ends `text` (`lowered`)
    starts: at least MIN_TERM_CHARS and shorter than `s`, at a place of `text` that is not
    inside a word (`server.core.word_edges`), or at any place of a `cleaned` text;
    len(text) for none. A fragment starts with the spelling's first characters, so each
    place the text's last len(s) characters hold them is one candidate, found in one scan
    of them."""
    n = len(text)
    head = s[:MIN_TERM_CHARS]
    p = lowered.find(head, max(0, n - len(s) + 1))
    while p != -1 and n - p >= MIN_TERM_CHARS:
        if (cleaned or not INSIDE_A_WORD.match(text, p)) and s.startswith(lowered[p:]):
            return p
        p = lowered.find(head, p + 1)
    return n
