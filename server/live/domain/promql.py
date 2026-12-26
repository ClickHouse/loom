"""PromQL as a live source reads it: the query's tokens, the live source's enforced label
matchers added to every selector, the range, step and point checks made before any
request, and a template's placeholders filled from bound parameters.

The matchers are defence in depth, never the boundary: the credential, a tenant header or
a label-enforcing proxy in front of the API decides what a query can read. `inject` adds
each matcher to every selector the query names, and the runner later drops any series a
matcher contradicts (`matches`). A metric named like a keyword (`by`, `on`) is written
`{__name__="by"}`: `inject` never guesses. It refuses text it cannot read and, where it
adds matchers, a keyword where an expression starts and a selector block or a label list
it cannot read.

Pure: no I/O. The query text, its parameters and the tenant value are never logged.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar, Final, Literal, Protocol

from server.core.caller_regex import PatternTooLargeError, compile_caller_regex
from server.core.errors import ValidationError
from server.core.ttl_cache import memo
from server.live.domain import spec
from server.live.domain.model import ADHOC_OPERATION, Limits, Operation, Param, Spec
from server.live.domain.spec import Bound, SpecRefusal, StatementRules

KEYWORDS: Final = frozenset(
    {
        "by",
        "without",
        "on",
        "ignoring",
        "group_left",
        "group_right",
        "offset",
        "bool",
        "and",
        "or",
        "unless",
        "atan2",
        "inf",
        "nan",
    }
)
AGGREGATIONS: Final = frozenset(
    {
        "sum",
        "avg",
        "count",
        "min",
        "max",
        "stddev",
        "stdvar",
        "topk",
        "bottomk",
        "quantile",
        "count_values",
        "group",
        "limitk",
        "limit_ratio",
    }
)
# The keywords a parenthesised list of label names follows.
LABEL_LIST_AFTER: Final = frozenset(
    {"by", "without", "on", "ignoring", "group_left", "group_right"}
)
# The keywords that join two expressions, and those that modify the operator before them.
_BINARY_WORDS: Final = frozenset({"and", "or", "unless", "atan2"})
_MODIFIERS: Final = frozenset({"on", "ignoring", "bool", "group_left", "group_right"})
# The keywords that are numbers.
_NUMBER_WORDS: Final = frozenset({"inf", "nan"})
_MATCH_OPS: Final = frozenset({"=", "!=", "=~", "!~"})
# The longest query, with the matchers added, a request sends.
# not a setting: a protocol bound, alike on every deployment
INJECTED_MAX_CHARS: Final = 262_144
# The parameters a query's request takes from the call rather than from the template.
RANGE_PARAMS: Final = ("start", "end", "step")
INSTANT_PARAMS: Final = ("time",)
REQUEST_PARAMS: Final = frozenset({*RANGE_PARAMS, *INSTANT_PARAMS})

QueryKind = Literal["range", "instant"]


class PromqlUnreadable(ValueError):
    """Text whose selectors cannot be read; its message is fixed words and a position,
    never the text. `rule` names the refusal on a call's rewrite."""

    rule: ClassVar[str] = "unreadable"


class PromqlTooLong(PromqlUnreadable):
    """Text that passes `INJECTED_MAX_CHARS` once the matchers are added."""

    rule: ClassVar[str] = "too_long"


class MatcherLike(Protocol):
    @property
    def label(self) -> str: ...
    @property
    def op(self) -> str: ...
    @property
    def value(self) -> str: ...


TokenKind = Literal["ident", "string", "number", "duration", "punct", "op"]


@dataclass(frozen=True, slots=True)
class Token:
    kind: TokenKind
    text: str = field(repr=False)
    start: int
    end: int


_IDENT = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_LABEL = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_DURATION = re.compile(r"(?:[0-9]+(?:ms|s|m|h|d|w|y))+")
_DURATION_PART = re.compile(r"([0-9]+)(ms|s|m|h|d|w|y)")
_NUMBER = re.compile(r"0[xX][0-9a-fA-F]+|(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_STRINGS: Final[Mapping[str, re.Pattern[str]]] = {
    '"': re.compile(r'"(?:[^"\\\n]|\\.)*"'),
    "'": re.compile(r"'(?:[^'\\\n]|\\.)*'"),
    "`": re.compile(r"`[^`]*`"),
}
# Longest first, so `=~` is never read as `=`.
_OPERATORS: Final = (
    "==",
    "!=",
    "<=",
    ">=",
    "=~",
    "!~",
    "+",
    "-",
    "*",
    "/",
    "%",
    "^",
    "<",
    ">",
    "=",
)
_PUNCT: Final = frozenset("{}()[],:@")
# A comment ends at either line break, as the query API's lexer ends one.
_LINE_END = re.compile(r"[\r\n]")
_CLOSING: Final[Mapping[str, str]] = {")": "(", "]": "[", "}": "{"}
_UNIT_S: Final[Mapping[str, float]] = {
    "ms": 0.001,
    "s": 1,
    "m": 60,
    "h": 3_600,
    "d": 86_400,
    "w": 604_800,
    "y": 31_536_000,
}


def _digit(c: str) -> bool:
    """Whether `c` is an ASCII digit, the only digit PromQL reads: `str.isdigit` also takes
    other scripts' digits and superscripts."""
    return "0" <= c <= "9"


def _comment_end(text: str, at: int) -> int:
    """Where the `#` comment at `at` ends: its first `\\r` or `\\n`, else the end of
    `text`."""
    found = _LINE_END.search(text, at)
    return len(text) if found is None else found.start()


def tokens(text: str) -> list[Token]:
    """The tokens of `text`: identifiers, strings (double- and single-quoted with
    escapes, back-quoted raw), numbers (decimal, hex, exponent), durations, punctuation
    and operators; white space and `#` comments, each to its line's end, dropped. Inside
    square brackets `:` is punctuation, elsewhere it may start an identifier (a recording
    rule's name). Anything else raises PromqlUnreadable."""
    out: list[Token] = []
    depth_square = 0
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
            continue
        if c == "#":
            i = _comment_end(text, i)
            continue
        if c in _STRINGS:
            found = _STRINGS[c].match(text, i)
            if found is None:
                raise PromqlUnreadable(f"an unclosed string at character {i + 1}")
            out.append(Token("string", found.group(), i, found.end()))
            i = found.end()
            continue
        if _digit(c) or (c == "." and i + 1 < n and _digit(text[i + 1])):
            found = _DURATION.match(text, i)
            kind: TokenKind = "duration"
            if found is None:
                # Never None: `_NUMBER` reads any ASCII digit, or a point and one.
                found, kind = _NUMBER.match(text, i), "number"
                assert found is not None
            out.append(Token(kind, found.group(), i, found.end()))
            i = found.end()
            continue
        if c in _PUNCT and not (c == ":" and depth_square == 0):
            depth_square += (c == "[") - (c == "]")
            out.append(Token("punct", c, i, i + 1))
            i += 1
            continue
        found = (_LABEL if depth_square else _IDENT).match(text, i)
        if found is not None:
            out.append(Token("ident", found.group(), i, found.end()))
            i = found.end()
            continue
        op = next((o for o in _OPERATORS if text.startswith(o, i)), None)
        if op is None:
            raise PromqlUnreadable(f"a character it cannot read at character {i + 1}")
        out.append(Token("op", op, i, i + len(op)))
        i += len(op)
    return out


def escape(value: str) -> str:
    """`value` as the inside of a double-quoted PromQL string."""
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


_META = re.compile(r"([\\.+*?()|\[\]{}^$])")


def quote_meta(value: str) -> str:
    """`value` as a regular expression that matches it literally, as RE2 reads it: each
    metacharacter behind a backslash."""
    return _META.sub(r"\\\1", value)


def render_matcher(m: MatcherLike) -> str:
    """`label op "value"`, the value escaped."""
    return f'{m.label}{m.op}"{escape(m.value)}"'


def _check(open_brackets: list[str], t: Token) -> None:
    if not open_brackets or open_brackets.pop() != _CLOSING[t.text]:
        raise PromqlUnreadable(f"an unbalanced {t.text} at character {t.start + 1}")


def _closing(toks: Sequence[Token], at: int, close: str) -> int:
    """The index of the first `close` after `at`, raising when there is none."""
    for j in range(at + 1, len(toks)):
        if toks[j].kind == "punct" and toks[j].text == close:
            return j
    raise PromqlUnreadable(f"an unclosed {toks[at].text} at character {toks[at].start + 1}")


def _is(t: Token | None, text: str) -> bool:
    return t is not None and t.kind == "punct" and t.text == text


def _at(toks: Sequence[Token], j: int) -> Token | None:
    return toks[j] if j < len(toks) else None


def _label(t: Token | None) -> bool:
    """Whether `t` is a label name: a name with no colon, or a string."""
    return t is not None and (
        t.kind == "string" or (t.kind == "ident" and _LABEL.fullmatch(t.text) is not None)
    )


def _label_at(toks: Sequence[Token], j: int) -> int:
    """The index after the label name at `j`; -1 when none stands there."""
    return j + 1 if _label(_at(toks, j)) else -1


def _matcher_at(toks: Sequence[Token], j: int) -> int:
    """The index after the matcher at `j`: `label op "value"`, or a lone string naming the
    metric; -1 when none stands there."""
    t, op, value = _at(toks, j), _at(toks, j + 1), _at(toks, j + 2)
    if t is not None and t.kind == "string" and (_is(op, ",") or _is(op, "}")):
        return j + 1
    if _label(t) and op is not None and op.kind == "op" and op.text in _MATCH_OPS:
        return j + 3 if value is not None and value.kind == "string" else -1
    return -1


def _unreadable_list(toks: Sequence[Token], j: int) -> PromqlUnreadable:
    t = _at(toks, j)
    where = "the end" if t is None else f"character {t.start + 1}"
    return PromqlUnreadable(f"a list it cannot read at {where}")


def _list_end(
    toks: Sequence[Token], at: int, close: str, item: Callable[[Sequence[Token], int], int]
) -> int:
    """The index of the `close` ending the list that opens at `at`: items `item` reads,
    comma-separated, a trailing comma allowed. Anything else raises, so no selector hides
    in a list, nor an `or` between a block's matchers that would read series they
    exclude."""
    j = at + 1
    while not _is(_at(toks, j), close):
        after = item(toks, j)
        if after < 0:
            raise _unreadable_list(toks, j)
        if _is(_at(toks, after), ","):
            j = after + 1
        elif _is(_at(toks, after), close):
            j = after
        else:
            raise _unreadable_list(toks, after)
    return j


# The (range, resolution) of each `[range]` and `[range:resolution]` of a query, in
# seconds; the resolution None when a subquery leaves it out.
Ranges = tuple[tuple[float, float | None], ...]


@dataclass(frozen=True, slots=True)
class Injected:
    """A query as `inject` read it: its text with the matchers, and its ranges."""

    text: str = field(repr=False)
    ranges: Ranges


def inject(
    text: str, matchers: Sequence[MatcherLike], *, max_chars: int = INJECTED_MAX_CHARS
) -> Injected:
    """`text` with every selector given `matchers`, and its ranges, from one read of its
    tokens: whatever of a query Loom cannot read is refused here, as a call resolves, a
    spec is set or a template is rendered, before any request. A `{` opens a matcher
    block (PromQL has no other braces) of `label op "value"` items, and the matchers go
    before its `}`. A bare metric name, an identifier outside brackets that is no keyword,
    is not followed by `(` or `{`, is no aggregation followed by `by` or `without`, and is
    not in the label list after one of `LABEL_LIST_AFTER`, gets `{matchers}` right after
    it. Raises PromqlUnreadable on a token it cannot read or a range that is no duration
    or number, whatever the matchers. The selectors are read only to place matchers: with
    some to add, it also raises PromqlUnreadable on a keyword where an expression starts
    (an API reads `rate(by[5m])` as a metric named `by`), a block or a label list holding
    anything else, or unbalanced brackets, and PromqlTooLong on text past `max_chars` with
    the matchers. With `matchers` empty the text is unchanged, byte for byte."""
    toks = tokens(text)
    ranges = _ranges(toks)
    return Injected(_injected(text, toks, matchers, max_chars) if matchers else text, ranges)


def _injected(
    text: str, toks: Sequence[Token], matchers: Sequence[MatcherLike], max_chars: int
) -> str:
    """`text`, read as `toks`, with the matchers, which are not empty."""
    inserts = _inserts(toks, ",".join(render_matcher(m) for m in matchers))
    if len(text) + sum(len(added) for _, added in inserts) > max_chars:
        raise PromqlTooLong(f"a query past {max_chars} characters with the matchers")
    out: list[str] = []
    at = 0
    for pos, added in inserts:
        out += (text[at:pos], added)
        at = pos
    out.append(text[at:])
    return "".join(out)


def _inserts(toks: Sequence[Token], rendered: str) -> list[tuple[int, str]]:
    """Where each selector of `toks` takes the matchers `rendered`, in text order, and
    the text it takes: `{rendered}` after a bare metric name, `rendered` before a block's
    `}`, after a comma unless one ends the block. Raises as `inject` says."""
    # Shared by every insert, so a query naming many selectors holds one copy of each.
    braced, joined = "{" + rendered + "}", "," + rendered
    inserts: list[tuple[int, str]] = []
    open_brackets: list[str] = []
    square = 0
    # Whether the next token stands where an expression starts, and whether a binary
    # operator's modifier may stand there.
    starts, modifiable = True, False
    i = 0
    while i < len(toks):
        t, nxt = toks[i], _at(toks, i + 1)
        if _is(t, "{"):
            if square:
                raise PromqlUnreadable(
                    f"a matcher block inside brackets at character {t.start + 1}"
                )
            j = _list_end(toks, i, "}", _matcher_at)
            empty = _is(toks[j - 1], "{") or _is(toks[j - 1], ",")
            inserts.append((toks[j].start, rendered if empty else joined))
            i, starts, modifiable = j + 1, False, False
            continue
        if t.kind == "punct":
            if t.text in "([":
                open_brackets.append(t.text)
                square += t.text == "["
            elif t.text in ")]}":
                _check(open_brackets, t)
                square -= t.text == "]"
            starts, modifiable = t.text in "(,@", False
        elif t.kind == "op":
            starts, modifiable = True, True
        elif t.kind == "ident" and not square:
            word = t.text.lower()
            if word in _NUMBER_WORDS:
                starts, modifiable = False, False
            elif word in KEYWORDS:
                if starts and not (modifiable and word in _MODIFIERS):
                    raise PromqlUnreadable(
                        f"a keyword where an expression starts at character {t.start + 1}"
                    )
                if word in LABEL_LIST_AFTER and _is(nxt, "("):
                    i = _list_end(toks, i + 1, ")", _label_at)
                starts = modifiable = word in _BINARY_WORDS or word in _MODIFIERS
            else:
                grouped = (
                    word in AGGREGATIONS
                    and nxt is not None
                    and nxt.kind == "ident"
                    and nxt.text.lower() in ("by", "without")
                )
                if not (_is(nxt, "(") or _is(nxt, "{") or grouped):
                    inserts.append((t.end, braced))
                starts, modifiable = False, False
        else:
            starts, modifiable = False, False
        i += 1
    if open_brackets:
        raise PromqlUnreadable(f"an unclosed {open_brackets[-1]}")
    return inserts


def duration_s(text: str) -> float:
    """A duration's seconds: `1h30m` is 5400."""
    return sum(int(n) * _UNIT_S[unit] for n, unit in _DURATION_PART.findall(text))


def _span(t: Token) -> float:
    if t.kind == "duration":
        return duration_s(t.text)
    if t.kind == "number":
        return float(int(t.text, 16)) if t.text.lower().startswith("0x") else float(t.text)
    raise PromqlUnreadable(f"a range it cannot read at character {t.start + 1}")


def _ranges(toks: Sequence[Token]) -> Ranges:
    """The ranges `toks` hold, in text order."""
    out: list[tuple[float, float | None]] = []
    for i, t in enumerate(toks):
        if not _is(t, "["):
            continue
        inside = toks[i + 1 : _closing(toks, i, "]")]
        if len(inside) == 1:
            out.append((_span(inside[0]), None))
        elif len(inside) == 2 and _is(inside[1], ":"):
            out.append((_span(inside[0]), None))
        elif len(inside) == 3 and _is(inside[1], ":"):
            out.append((_span(inside[0]), _span(inside[2])))
        else:
            raise PromqlUnreadable(f"a range it cannot read at character {t.start + 1}")
    return tuple(out)


def points(start: datetime, end: datetime, step_s: float) -> int:
    """The points one series of a range query holds."""
    return int((end - start).total_seconds() // step_s) + 1


@dataclass(frozen=True, slots=True)
class Precheck:
    """What the checks before a request found: a refusal's reason and the parameter it
    names, and the points one series would hold."""

    reason: Literal["param_invalid", "estimate_over_budget", "required_filter_missing"] | None
    # The parameter it names; "" for a range written in the query.
    field: str = ""
    points: int = 0
    # The smallest step and the widest range the points cap allows.
    min_step_s: float = 0.0
    max_range_s: float = 0.0
    # The span the refusal is about: the range asked, or a range in the query.
    span_s: float = 0.0


def precheck(
    start: datetime | None,
    end: datetime | None,
    step_s: float | None,
    ranges: Ranges,
    limits: Limits,
) -> Precheck:
    """The checks before any request, in order: a step below `min_step_s` is
    `param_invalid` (step); a range wider than `max_range_s` is `required_filter_missing`
    (start); more points per series than `max_points_per_series` is
    `estimate_over_budget`, with the smallest step and the widest range the cap allows,
    both within the range cap, since the range passed it; a `[range]` of the query's
    `ranges` (`inject`) wider than `max_range_s` is `required_filter_missing`; a subquery
    resolution below `min_step_s` is `param_invalid`. An instant query (no step) checks
    only the query's ranges, with points 1."""
    pts = 1
    if start is not None and end is not None and step_s is not None:
        span = (end - start).total_seconds()
        pts = points(start, end, step_s) if step_s > 0 else 0
        if step_s < limits.min_step_s:
            return Precheck("param_invalid", "step", pts)
        if span > limits.max_range_s:
            return Precheck("required_filter_missing", "start", pts, span_s=span)
        cap = limits.max_points_per_series
        if pts > cap:
            room = max(1, cap - 1)
            return Precheck(
                "estimate_over_budget",
                "step",
                pts,
                min_step_s=float(math.ceil(span / room)),
                max_range_s=step_s * room,
                span_s=span,
            )
    for rng, resolution in ranges:
        if rng > limits.max_range_s:
            return Precheck("required_filter_missing", "", pts, span_s=rng)
        if resolution is not None and resolution < limits.min_step_s:
            return Precheck("param_invalid", "", pts, span_s=resolution)
    return Precheck(None, "", pts)


# ---- templates

_PLACEHOLDER = re.compile(r"\$\{([a-z][a-z0-9_]{0,63})\}")
_REGEX_OPS = ("=~", "!~")
Place = Literal["string", "regex", "bare", "other"]
# The parameter types each placement takes.
PLACE_TYPES: Final[Mapping[Place, frozenset[str]]] = {
    "string": frozenset({"string", "enum"}),
    "regex": frozenset({"string", "enum"}),
    "bare": frozenset({"int", "float", "duration"}),
    "other": frozenset(),
}


@dataclass(frozen=True, slots=True)
class Placeholder:
    name: str
    start: int
    end: int
    place: Place


def _regex_value(template: str, quote_at: int) -> bool:
    """Whether the string opening at `quote_at` is a `=~` or `!~` matcher's value: the
    two characters before it, past any white space, read without a copy of the text."""
    j = quote_at
    while j > 0 and template[j - 1].isspace():
        j -= 1
    return template.startswith(_REGEX_OPS, j - 2) if j >= 2 else False


def placeholders(template: str) -> list[Placeholder]:
    """Every `${name}` of `template` and where it stands: inside a double-quoted string
    (`string`, or `regex` when the string is a `=~` or `!~` value), outside any string
    (`bare`), or anywhere else, a single-quoted or raw string or a comment (`other`).
    Raises PromqlUnreadable on a string left open."""
    out: list[Placeholder] = []
    i, n = 0, len(template)
    while i < n:
        c = template[i]
        if c in "\"'`":
            place: Place = "other"
            if c == '"':
                place = "regex" if _regex_value(template, i) else "string"
            opened = i
            i += 1
            while i < n and template[i] != c:
                if template[i] == "\\" and c != "`":
                    i += 2
                    continue
                if (found := _PLACEHOLDER.match(template, i)) is not None:
                    out.append(Placeholder(found.group(1), i, found.end(), place))
                    i = found.end()
                    continue
                i += 1
            if i >= n:
                raise PromqlUnreadable(f"an unclosed string at character {opened + 1}")
            i += 1
        elif c == "#":
            stop = _comment_end(template, i)
            out += [
                Placeholder(f.group(1), f.start(), f.end(), "other")
                for f in _PLACEHOLDER.finditer(template, i, stop)
            ]
            i = stop
        elif (found := _PLACEHOLDER.match(template, i)) is not None:
            out.append(Placeholder(found.group(1), i, found.end(), "bare"))
            i = found.end()
        else:
            i += 1
    return out


def _bare(value: Any, p: Param) -> str:
    if p.type == "duration":
        return f"{int(value)}s"
    if p.type == "float":
        return repr(float(value))
    return str(int(value))


def render_template(template: str, params: Mapping[str, Any], types: Mapping[str, Param]) -> str:
    """`template` with each `${name}` filled from the bound `params`: in a double-quoted
    string a string or enum value, escaped as a PromQL string, and in a `=~` or `!~`
    value a value that is no enum regex-quoted first; outside quotes an int, float or
    duration value as a number or a duration. Any other placement was refused when the
    spec was set; an optional value left out fills a string with nothing."""
    out: list[str] = []
    at = 0
    for ph in placeholders(template):
        p = types[ph.name]
        value = params.get(ph.name)
        if ph.place == "bare":
            text = _bare(value, p)
        else:
            raw = "" if value is None else str(value)
            text = escape(raw if ph.place == "string" or p.type == "enum" else quote_meta(raw))
        out += [template[at : ph.start], text]
        at = ph.end
    out.append(template[at:])
    return "".join(out)


# ---- matchers on answered series


# The memory RE2 keeps for one matcher's pattern, its DFA cache included: a pattern whose
# program passes it is refused, as one RE2 cannot read is.
# not a setting: a bound on what one process holds for the matchers of every source
PATTERN_MAX_MEM: Final = 1 << 20


def _compile(pattern: str) -> Any:
    """A matcher's regular expression as Prometheus 3 compiles it: RE2, with `.`
    matching a newline (anchored as `^(?s:…)$`). Prometheus 2 anchors `^(?:…)$`, so
    against it a `!~` matcher may withhold a series whose value holds a line break.
    Raises ValidationError for a pattern RE2 refuses, one past `PATTERN_MAX_MEM`
    included."""
    return compile_caller_regex(pattern, dot_nl=True, match_only=True, max_mem=PATTERN_MAX_MEM)


@memo(maxsize=256)
def _compiled(pattern: str) -> Any:
    """The compiled pattern of a matcher a series is held against. Process-wide and
    holding tenants' patterns, so bounded twice: 256 entries, each at most
    `PATTERN_MAX_MEM`."""
    return _compile(pattern)


def regex_error(pattern: str) -> str | None:
    """Why `pattern` is refused: the bound and the remedy for one past `PATTERN_MAX_MEM`,
    else RE2's reason (`compile_caller_regex`'s words); None when it compiles. A
    request's body is validated before its caller's role is checked, so the pattern is
    compiled outside the memo and kept nowhere: the process holds only what a series is
    held against."""
    try:
        _compile(pattern)
    except PatternTooLargeError:
        mib = PATTERN_MAX_MEM >> 20
        return (
            f"compiles past RE2's memory bound of {mib} MiB; shorten the pattern or a "
            "counted repeat in it"
        )
    except ValidationError as e:
        return e.message
    return None


def matches(labels: Mapping[str, str], m: MatcherLike) -> bool | None:
    """Whether a series' `labels` satisfy `m`; None when the label is absent, as after an
    aggregation dropped it. `=~` and `!~` match the whole value, as PromQL anchors its
    regular expressions. Raises ValidationError for a pattern `_compile` refuses: a
    matcher that cannot be evaluated passes no value."""
    if m.label not in labels:
        return None
    value = labels[m.label]
    match m.op:
        case "=":
            return value == m.value
        case "!=":
            return value != m.value
        case "=~":
            return _compiled(m.value).fullmatch(value) is not None
        case "!~":
            return _compiled(m.value).fullmatch(value) is None
    return None


# ---- result shapes and specs

# The columns of each result type, as a run answers them and an operation declares them.
MATRIX: Final = (("metric", "Map(String, String)"), ("values", "Array(Tuple(Float64, String))"))
VECTOR: Final = (("metric", "Map(String, String)"), ("ts", "Float64"), ("value", "String"))
SCALAR: Final = (("ts", "Float64"), ("value", "String"))
RESULT_COLUMNS: Final[Mapping[str, tuple[tuple[str, str], ...]]] = {
    "matrix": MATRIX,
    "vector": VECTOR,
    "scalar": SCALAR,
    "string": SCALAR,
}
# The shapes each query kind may declare.
SHAPES: Final[Mapping[str, tuple[tuple[tuple[str, str], ...], ...]]] = {
    "range": (MATRIX,),
    "instant": (VECTOR, SCALAR),
}


@dataclass(frozen=True, slots=True)
class _Probe:
    """A matcher `inject` is tried with when a spec is set: the registration's own are
    added at each run."""

    label: str = "loom_check"
    op: str = "="
    value: str = ""


def query_kind(op: Operation) -> QueryKind:
    """A PromQL operation's query kind."""
    return "instant" if op.body.get("query") == "instant" else "range"


def _request_params(op: Operation, at: str, limits: Limits) -> list[SpecRefusal]:
    """A range query's start and end (a required datetime pair) and step (a required
    duration whose min is at least `min_step_s`), and an instant query's optional `time`,
    none of them paired."""
    declared = {p.name: p for p in op.params}
    where = f"{at}.params"
    if query_kind(op) == "instant":
        if wrong := sorted(n for n in RANGE_PARAMS if n in declared):
            return [SpecRefusal(where, "query_params", f"an instant query takes no {wrong[0]}")]
        t = declared.get("time")
        if t is not None and (t.type != "datetime" or t.pair is not None):
            return [SpecRefusal(where, "query_params", "time is an unpaired datetime")]
        return []
    if "time" in declared:
        return [SpecRefusal(where, "query_params", "a range query takes no time")]
    start, end, step = (declared.get(n) for n in RANGE_PARAMS)
    if start is None or end is None or step is None:
        return [SpecRefusal(where, "query_params", "start, end and step are each declared")]
    if not (start.required and end.required and step.required):
        return [SpecRefusal(where, "query_params", "start, end and step are each required")]
    if start.type != "datetime" or end.type != "datetime" or start.pair != "end":
        return [SpecRefusal(where, "query_params", "start and end are a datetime pair")]
    if step.type != "duration":
        return [SpecRefusal(where, "query_params", "step is a duration")]
    if step.min is None or step.min < limits.min_step_s:
        return [SpecRefusal(f"{where}.step.min", "limit", "min_step_s")]
    return []


def _placeholder_refusals(op: Operation, at: str) -> list[SpecRefusal]:
    """Each `${name}` names another declared parameter, none of the request's, of a type
    its placement takes, and a bare one a required parameter; each declared parameter
    but the request's is in one."""
    where = f"{at}.promql"
    declared = {p.name: p for p in op.params}
    try:
        found = placeholders(op.body["promql"])
    except PromqlUnreadable as e:
        return [SpecRefusal(where, "query_unreadable", str(e))]
    refused: list[SpecRefusal] = []
    used: set[str] = set()
    for ph in found:
        p = declared.get(ph.name)
        if p is None or ph.name in REQUEST_PARAMS:
            refused.append(SpecRefusal(where, "placeholder_undeclared", ph.name))
            continue
        used.add(ph.name)
        fits = p.type in PLACE_TYPES[ph.place] and (ph.place != "bare" or p.required)
        if not fits:
            refused.append(SpecRefusal(where, "placeholder_type", ph.name))
    refused += [
        SpecRefusal(f"{at}.params[{j}].name", "param_unused", p.name)
        for j, p in enumerate(op.params)
        if p.name not in used and p.name not in REQUEST_PARAMS
    ]
    return list(dict.fromkeys(refused))


def _body(op: Operation, at: str) -> list[SpecRefusal]:
    """A PromQL operation's body: a template and its query kind, and nothing else."""
    if any(b in op.body for b in ("sql", "view", "endpoint")) or "promql" not in op.body:
        return [SpecRefusal(at, "engine_body", "a PromQL query: promql and query")]
    if "query" not in op.body:
        return [SpecRefusal(f"{at}.query", "query_params", "query is range or instant")]
    return []


def _statement(op: Operation, at: str, limits: Limits) -> list[SpecRefusal]:
    """A PromQL operation is a query whose request parameters, placeholders and columns
    fit its query kind."""
    found: list[SpecRefusal] = []
    if op.kind != "query":
        found.append(SpecRefusal(f"{at}.kind", "shape", "a PromQL operation is a query"))
    found += _request_params(op, at, limits)
    found += _placeholder_refusals(op, at)
    if op.columns not in SHAPES[query_kind(op)]:
        found.append(SpecRefusal(f"{at}.columns", "columns_shape", query_kind(op)))
    return found


def golden_refusals(op: Operation, at: str, bound: Bound) -> list[SpecRefusal]:
    """The template rendered with an operation's bound golden parameters reads: its
    selectors take a matcher and its ranges are durations."""
    try:
        text = render_template(op.body["promql"], bound.values, {p.name: p for p in op.params})
        inject(text, (_Probe(),))
    except PromqlUnreadable as e:
        return [SpecRefusal(f"{at}.promql", "query_unreadable", str(e))]
    return []


def parse_spec(
    raw: Mapping[str, Any],
    *,
    namespace: str,
    source_name: str,
    limits: Limits,
    now: datetime,
    cluster_reads: bool = False,
    attest_read_posts: Sequence[str] = (),
) -> Spec | list[SpecRefusal]:
    """The PromQL engine's spec parser (`spec.parse_spec`): an operation's body is
    `{"promql": <template>, "query": "range" | "instant"}`, and its columns are its query
    kind's result shape. `cluster_reads` and `attest_read_posts` are other engines'
    options, which a PromQL source never has and the shared rules refuse."""

    def statement(op: Operation, at: str) -> list[SpecRefusal]:
        return _statement(op, at, limits)

    return spec.parse_spec(
        raw,
        namespace=namespace,
        source_name=source_name,
        limits=limits,
        now=now,
        cluster_reads=cluster_reads,
        attest_read_posts=attest_read_posts,
        rules=StatementRules(_body, statement, golden_refusals),
    )


def adhoc_operation(params: Mapping[str, Any], limits: Limits) -> Operation:
    """The fixed parameters an ad hoc query binds through: a range's start and end, a
    required datetime pair no wider than `max_range_s`, and step, a duration of at least
    `min_step_s`, when any of the three is sent, as a range operation declares them;
    else an instant's optional time."""
    declared: tuple[Param, ...]
    if any(n in params for n in RANGE_PARAMS):
        declared = (
            Param("start", "datetime", required=True, pair="end", max_range_s=limits.max_range_s),
            Param("end", "datetime", required=True, pair="start"),
            Param("step", "duration", required=True, min=limits.min_step_s),
        )
        kind: QueryKind = "range"
    else:
        declared, kind = (Param("time", "datetime"),), "instant"
    return Operation(
        id=ADHOC_OPERATION,
        kind="query",
        title="",
        description="",
        body={"query": kind},
        params=declared,
    )
