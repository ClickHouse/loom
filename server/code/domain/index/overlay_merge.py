"""One changed file's index edges merged with the edges of its sent text.

The index binds a file's calls with more than its text: headers, receiver types, import
chains and the compiler tier. A parse of the sent text alone binds fewer. So the file's
index rows are not simply replaced by the parsed edges: each row is looked for in the sent
text. A row found keeps its target at its new line, a row not found is removed, and only a
parsed edge that answers to no row is new.

Pure: no I/O, no settings. `server/code/app/index/pr_overlay.py` reads the rows.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Any, Literal

from server.code.domain.extract.lang_sql_model import STATEMENT_KIND
from server.code.domain.extract.name_scope import SCRIPT, qualified_name_class
from server.code.domain.extract.spans import last_span_at
from server.code.domain.extract.treesitter import file_symbol_id
from server.core.ttl_cache import memo

OVERLAY_TIER = "overlay"
SURE = 0.8  # from this confidence the parser bound a call inside its own file or class
# not a setting: the calls on one side of an exact pairing, whose cost is the product of the
# two; more are paired in order
PAIR_MAX = 64
# The names of the sites whose text does not say what they call, which no source name is:
CONSTRUCTION = "()"  # a C++ member or element whose type a header declares
ELEMENT = "<>"  # an Angular element, which has its component's selector

_FUNCTIONS = frozenset({"function", "method", "test"})
_CLASSES = frozenset({"class", "struct"})
# A constructor under the name its language gives it; the source writes the class's
_CONSTRUCTORS = frozenset({"constructor", "__init__", "__new__", "__construct", "<init>"})
_SEPARATOR = re.compile(r"::|[./#]")
_OPERATOR = re.compile(r"operator(\W.*)")
# One template argument list with no list inside it; `<=>` names an operator.
_TEMPLATE_ARGUMENTS = re.compile(r"<(?!=>)[^<>]*>")
_WORD = re.compile(r"[\w$]+")
# Starts the kind of a group whose rows come from the SQL in the file's strings
_SQL = "sql "

# bare name -> its definitions, each (symbol id, qualified name, kind)
NameTable = dict[str, list[tuple[str, str, str]]]


@dataclass(frozen=True, slots=True)
class OverlayEdge:
    edge_kind: str
    from_symbol_id: str
    to_symbol_id: str
    from_qualified_name: str
    to_qualified_name: str
    path: str
    line: int
    confidence: float

    def row(self) -> dict[str, Any]:
        """The shape `CodeRepo.edges_for_symbols` returns, tier `overlay`."""
        return {
            "tier": OVERLAY_TIER,
            "edge_kind": self.edge_kind,
            "to_symbol_id": self.to_symbol_id,
            "from_symbol_id": self.from_symbol_id,
            "path": self.path,
            "line": self.line,
            "from_qualified_name": self.from_qualified_name,
            "to_qualified_name": self.to_qualified_name,
            "confidence": self.confidence,
            "is_live": 1,
        }


_Change = Literal["added", "removed", "moved", "unresolved"]


@dataclass(frozen=True, slots=True)
class OverlayChange:
    change: _Change
    path: str
    line: int  # in the text as sent; for "removed" the indexed line
    was_line: int  # the indexed line, `line` for "unresolved"; 0 for "added"
    caller: str
    callee: str
    # the ends' ids, which select the change for a walk's frontier; never on the wire
    from_id: str = ""
    to_id: str = ""


@dataclass(frozen=True, slots=True)
class CallSite:
    caller: str  # a function, a class or the file's path
    name: str  # bare, a template's whole (`chart.name`), or `CONSTRUCTION` or `ELEMENT`
    line: int
    # of a declined call, as `CallMiss` has them
    text: str = ""
    disposition: str = ""
    candidates: int = 0


@dataclass(frozen=True, slots=True)
class Definition:
    name: str  # qualified, without parameters
    symbol_id: str
    kind: str
    start: int  # lines from 1, both ends inclusive
    end: int
    # the types a Go type embeds, each `package::Type`: its own package, or the name the file
    # has for another
    embeds: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class SentText:
    """The sent text as a name is looked for in it: each part has its lines."""

    code: str = ""  # without its comments, imports and strings
    quoted: str = ""  # what its strings hold
    # the names it imports, without their modules, where the compiler tier has rows of them
    imported: str = ""
    aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # `x as y`: x -> (y,)
    # a name the file gives another module's default export -> the module as written
    defaults: Mapping[str, str] = field(default_factory=dict)
    # the name a Go file has for a package -> the last part of its import path
    packages: Mapping[str, str] = field(default_factory=dict)
    # Go selectors that share their spelling with a local type, by name and line.
    go_selectors: frozenset[tuple[str, int]] = frozenset()


@dataclass(frozen=True, slots=True)
class FileMerge:
    edges: tuple[OverlayEdge, ...]
    changes: tuple[OverlayChange, ...]
    misses: tuple[CallSite, ...]  # calls the extractor or the index declined


# ---- names ---------------------------------------------------------------------


def norm(qualified: str) -> str:
    """`qualified` without a trailing parameter list, which the compiler tier can write.
    A route directory's parentheses (`app.(admin).page::Foo`) and `operator()` stay."""
    if not qualified.endswith(")"):
        return qualified
    depth = 0
    for i in range(len(qualified) - 1, -1, -1):
        depth += (qualified[i] == ")") - (qualified[i] == "(")
        if not depth:
            head = qualified[:i]
            cut = head and head[-1] not in ":./#" and not head.endswith("operator")
            return head if cut else qualified
    return qualified


def without_template_arguments(qualified: str) -> str:
    """`qualified` as the compiler tier names a member of a template, `Box::init` for
    `Box<T>::init`."""
    dropped = 1
    while dropped:  # innermost first: `A<B<int>>` takes two passes
        qualified, dropped = _TEMPLATE_ARGUMENTS.subn("", qualified)
    return qualified


@memo(maxsize=16_384)
def _segments(qualified: str) -> tuple[tuple[str, ...], str]:
    """(the name's parts as the source writes it, where a constructor is its class; the
    constructor's own name, '' for anything else)."""
    head, _, last = norm(qualified).rpartition("::")
    parts = (
        [*_SEPARATOR.split(head), last]
        if _OPERATOR.fullmatch(last)  # `operator/` holds a separator
        else _SEPARATOR.split(f"{head}::{last}" if head else last)
    )
    constructor = ""
    while len(parts) > 1 and (parts[-1] in _CONSTRUCTORS or parts[-1] == parts[-2]):
        constructor = constructor or parts[-1]
        parts.pop()
    return tuple(parts), constructor


def bare(qualified: str) -> str:
    """The name a call to `qualified` is written with."""
    return _segments(qualified)[0][-1]


def _constructor(callees: Iterable[str]) -> str:
    """The own name of a constructor among `callees`, '' when none is one."""
    return next((name for c in callees if (name := _segments(c)[1])), "")


def _of_module(qualified: str) -> bool:
    """Whether a module holds `qualified` itself, and no class of it."""
    return norm(qualified).count("::") == 1


def inside(name: str, scope: str) -> bool:
    """Whether `name` is of a definition in the definition `scope`, both in one spelling."""
    return name.startswith(scope) and _SEPARATOR.match(name, len(scope)) is not None


def same_name(a: str, b: str) -> bool:
    """Whether two names of one tier are one definition's, a constructor's its class's."""
    return _segments(a)[0] == _segments(b)[0]


def one_target(a: str, b: str) -> bool:
    """Whether the spellings of the two tiers can name one definition. Both write the module
    of a script's in full, and names of one length differ in a part that counts. Else the
    last two parts agree, or all of the shorter one (`a.b.util::Recv.Name`,
    `example.com/a/b::Recv::Name`)."""
    left, right = _segments(a)[0], _segments(b)[0]
    if len(left) == len(right) or qualified_name_class(a) == qualified_name_class(b) == SCRIPT:
        return left == right
    n = min(2, len(left), len(right))
    return left[-n:] == right[-n:]


# ---- one text's definitions and lines ------------------------------------------


class _Definitions:
    """The definitions of one version of the file, by name and by line. An SQL statement in a
    string is none: its number changes with every statement above it, and the function around
    it, else the file, holds its text."""

    def __init__(self, path: str, defs: Iterable[Definition]) -> None:
        self.path = path
        ordered = sorted(defs, key=lambda d: (d.start, -d.end))
        self.all = [d for d in ordered if d.kind != STATEMENT_KIND]
        self.statements = frozenset(d.name for d in ordered if d.kind == STATEMENT_KIND)
        scopes = {d.name.partition("::")[0] for d in self.all}
        self.scope = scopes.pop() if len(scopes) == 1 else ""  # its module, '' in most of C++
        self._named: dict[str, list[Definition]] = {}
        self._bare: dict[str, list[Definition]] = {}
        for d in self.all:
            self._named.setdefault(d.name, []).append(d)
            self._bare.setdefault(bare(d.name), []).append(d)
        self.function_at = self._locator(_FUNCTIONS)
        self.class_at = self._locator(_CLASSES)

    def _locator(self, kinds: frozenset[str]) -> Callable[[int], Definition | None]:
        return last_span_at([(d.start, d.end, d) for d in self.all if d.kind in kinds])

    def named(self, name: str, line: int) -> Definition | None:
        """The definition of `name` around `line`, else the nearest one (an overload, or a
        function whose decorator is on `line`)."""
        around = self.function_at(line)
        if around is not None and around.name == name:
            return around
        return min(self._named.get(name, ()), key=lambda d: _distance(d, line), default=None)

    def unit(self, name: str, line: int) -> Definition | str:
        """The definition the parser calls `name`, else the function around `line`, else the
        file or a unit the parse does not define, by its name."""
        found = self.named(name, line) or self.function_at(line)
        return found or (self.path if name in self.statements else name)

    def spelled(self, name: str, line: int) -> Definition | None:
        """The definition of `name` in either tier's spelling, None when it could be one of
        several."""
        found = self.named(name, line)
        if found is None and name != self.path:
            alike = [d for d in self._bare.get(bare(name), ()) if one_target(d.name, name)]
            found = alike[0] if len(alike) == 1 else None
        return found

    def starts_of(self, name: str) -> set[int]:
        return {d.start for d in self._bare.get(name, ())}

    def caller_of(self, row: Mapping[str, Any]) -> Definition | str:
        """The definition an index row is written in, the file's path at its top level. The
        parser names it. The compiler can name the nearest definition above instead, so
        there the line decides."""
        name, line = norm(str(row["from_qualified_name"])), int(row["line"])
        if str(row["tier"]) != "scip":
            return self.unit(name, line)
        if (function := self.function_at(line)) is not None:
            return function
        same = self._bare.get(bare(name), ())
        if not same:  # the index holds one path for a name a header and a source share
            return name
        around = [d for d in same if d.start <= line <= d.end]
        # a decorator's line belongs to the function under it
        below = [d for d in same if d.start > line and d.kind in _FUNCTIONS]
        if around or below:
            return around[-1] if around else below[0]
        return self.class_at(line) or self.path


def _distance(d: Definition, line: int) -> tuple[int, int]:
    return max(d.start - line, line - d.end, 0), d.end - d.start


def _counterparts(was: _Definitions, now: _Definitions) -> dict[Definition, Definition]:
    """Each indexed definition's form in the sent text: the one of its name and signature,
    else of its name, in a file that moved without the module, else the one new definition of
    its bare name (moved into a class), else the one new function between the same two kept
    neighbours (renamed)."""
    kept: dict[Definition, Definition] = {}
    taken: set[Definition] = set()

    def match(key: Callable[[Definition], object], *, alone: bool) -> None:
        old, new = _by(key, was.all, kept), _by(key, now.all, taken)
        for k, olds in old.items():
            news = new.get(k, [])
            if not alone or len(olds) == len(news) == 1:
                for a, b in zip(olds, news, strict=False):
                    kept[a] = b
                    taken.add(b)

    match(lambda d: (d.name, d.symbol_id), alone=False)
    match(lambda d: (d.name, d.kind in _FUNCTIONS), alone=False)
    if was.path != now.path and was.scope and now.scope:
        match(lambda d: (d.name.partition("::")[2], d.kind in _FUNCTIONS), alone=False)
    match(lambda d: (bare(d.name), d.kind in _FUNCTIONS), alone=True)
    for kinds in (_FUNCTIONS, _CLASSES):
        old = _gaps([d for d in was.all if d.kind in kinds], kept)
        new = _gaps([d for d in now.all if d.kind in kinds], {b: b for b in taken})
        for around, olds in old.items():
            if len(olds) == len(new.get(around, ())) == 1:
                kept[olds[0]] = new[around][0]
    return kept


def counterparts(
    path: str, indexed: Iterable[Definition], sent: Iterable[Definition]
) -> dict[Definition, Definition]:
    """`_counterparts` of every definition of the file `path`, in its two versions."""
    return _counterparts(_Definitions(path, indexed), _Definitions(path, sent))


def _by(
    key: Callable[[Definition], object], defs: Iterable[Definition], without: Collection[Definition]
) -> dict[object, list[Definition]]:
    out: dict[object, list[Definition]] = {}
    for d in defs:
        if d not in without:
            out.setdefault(key(d), []).append(d)
    return out


def _gaps(
    defs: list[Definition], kept: Mapping[Definition, Definition]
) -> dict[tuple[Definition | None, Definition | None], list[Definition]]:
    """The definitions not in `kept`, by the two kept ones around them."""
    out: dict[tuple[Definition | None, Definition | None], list[Definition]] = {}
    before: Definition | None = None
    between: list[Definition] = []
    for d in [*defs, None]:
        if d is not None and d not in kept:
            between.append(d)
            continue
        after = kept[d] if d is not None else None
        out[before, after] = between
        before, between = after, []
    return out


class _Words:
    """The lines of the sent text by the words on them, those in strings apart."""

    def __init__(self, text: SentText) -> None:
        self.lines = text.code.split("\n")
        self._code = _lines_by_word(self.lines)
        self._quoted = _lines_by_word(text.quoted.split("\n"))

    def decorated(self, start: int) -> int:
        """The first line of the decorators above a definition that starts at `start`."""
        while start > 1 and self.lines[start - 2].lstrip().startswith("@"):
            start -= 1
        return start

    def holding(self, name: str, start: int, end: int, *, quoted: bool) -> list[int]:
        """The lines of `start`..`end` whose code, or whose strings when `quoted`, hold `name`
        as a whole word, or whose code holds the sign of an operator."""
        if _WORD.fullmatch(name):
            found = (self._quoted if quoted else self._code).get(name, [])
            return found[bisect_left(found, start) : bisect_right(found, end)]
        sign = _OPERATOR.fullmatch(name)
        text = {"()": "(", "[]": "["}.get(s := sign[1].strip(), s) if sign else name
        if _WORD.fullmatch(text):  # `operator bool`
            return self.holding(text, start, end, quoted=quoted)
        return [n for n, line in enumerate(self.lines[start - 1 : end], start) if text in line]


def _lines_by_word(lines: Sequence[str]) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for n, line in enumerate(lines, start=1):
        for word in dict.fromkeys(_WORD.findall(line)):
            out.setdefault(word, []).append(n)
    return out


# ---- pairing -------------------------------------------------------------------

_FAR = 1 << 60


def definition_changes(
    path: str, indexed: Iterable[Definition], sent: Iterable[Definition]
) -> tuple[OverlayChange, ...]:
    """What the sent text of `path` does to its definitions, by name: one that only the text
    has is `added`, one that only the index has is `removed`, and one that starts on another
    line is `moved`."""
    was, now = _starts(indexed), _starts(sent)
    out: list[OverlayChange] = []
    for name in {**was, **now}:
        old, new = was.get(name, []), now.get(name, [])
        pairs = pair_lines(old, new, 0)
        out += [OverlayChange("moved", path, b, a, "", name) for a, b in pairs if a != b]
        removed = Counter(old) - Counter(a for a, _ in pairs)
        out += [OverlayChange("removed", path, a, a, "", name) for a in removed.elements()]
        added = Counter(new) - Counter(b for _, b in pairs)
        out += [OverlayChange("added", path, b, 0, "", name) for b in added.elements()]
    return tuple(sorted(out, key=lambda c: (c.line, c.callee)))


def _starts(defs: Iterable[Definition]) -> dict[str, list[int]]:
    """Name -> the first lines of its definitions, in order: the first of those with one name
    and signature, as the ingest keeps it. Without the SQL statements, whose names count the
    statements above them."""
    rows: dict[tuple[str, str], Definition] = {}
    for d in defs:
        if d.kind != STATEMENT_KIND:
            rows.setdefault((d.name, d.symbol_id), d)
    out: dict[str, list[int]] = {}
    for d in sorted(rows.values(), key=lambda d: d.start):
        out.setdefault(d.name, []).append(d.start)
    return out


def pair_lines(old: Sequence[int], new: Sequence[int], shift: int) -> list[tuple[int, int]]:
    """The lines of `old` and `new` (both sorted) that belong together, in order. The whole
    shorter side is paired: one to one for equal lengths, else with the least sum of
    `abs(new - (old + shift))`."""
    if len(old) == len(new) or max(len(old), len(new)) > PAIR_MAX:
        return list(zip(old, new, strict=False))
    if len(old) > len(new):
        return [(a, b) for b, a in pair_lines(new, old, -shift)]
    # best[j]: (cost, pairs) of the old lines read so far, all paired within new[:j]
    best: list[tuple[int, tuple[tuple[int, int], ...]]] = [(0, ())] * (len(new) + 1)
    for line in old:
        row: list[tuple[int, tuple[tuple[int, int], ...]]] = [(_FAR, ())]
        for j, other in enumerate(new):
            cost, pairs = best[j]
            here = (cost + abs(other - (line + shift)), (*pairs, (line, other)))
            row.append(min(row[j], here, key=lambda c: c[0]))
        best = row
    return list(best[-1][1])


@dataclass(slots=True, eq=False)
class _Call:
    """One call the index holds: the rows of one line that can name one target."""

    line: int
    rows: list[Mapping[str, Any]]
    callees: set[str]  # the rows', and those of the parser rows a compiler row stands for
    by_parser: bool  # one of them is in the parser's spelling, that of a parsed edge

    def calls(self, target: str) -> bool:
        """Whether `target`, the callee of a parsed edge, can be this call's."""
        same = same_name if self.by_parser else one_target
        return any(same(c, target) for c in self.callees)


_Caller = Definition | str  # str: the file's path, or a unit the parse has no definition of


@dataclass(slots=True)
class _Group:
    """The rows and parsed edges of one kind, from one caller, to one bare name."""

    kind: str
    caller: _Caller  # in the sent text
    name: str
    was: _Caller  # the indexed caller
    callees: set[str] = field(default_factory=set)  # qualified: the rows' and the edges'
    calls: list[_Call] = field(default_factory=list)  # not found in the sent text yet
    parsed: list[OverlayEdge] = field(default_factory=list)  # answering to no call yet
    lines: list[int] = field(default_factory=list)  # of the calls found

    @property
    def shift(self) -> int:
        """How far the caller moved, 0 when either place is unknown."""
        if isinstance(self.caller, str) or isinstance(self.was, str):
            return 0
        return self.caller.start - self.was.start

    def used(self) -> Counter[int]:
        """The lines an edge of the group is on."""
        return Counter([*self.lines, *(e.line for e in self.parsed)])


class _Merge:
    """The state of one `merge_file`."""

    def __init__(
        self,
        path: str,
        was_path: str,
        *,
        was: Iterable[Definition],
        now: Iterable[Definition],
        text: SentText,
        sites: Iterable[CallSite],
        declined: Iterable[CallSite],
        lost: frozenset[str],
    ) -> None:
        self.path = path
        self.was, self.now = _Definitions(was_path, was), _Definitions(path, now)
        self.kept = _counterparts(self.was, self.now)
        # the indexed name of a definition that moved with the file -> its form now
        self.moved_along = {
            a.name: b
            for a, b in self.kept.items()
            if path != was_path and a.name != b.name and bare(a.name) == bare(b.name)
        }
        # a sent definition -> the id the index holds it under, which its callers point at
        self.indexed = {
            (b.name, b.symbol_id): a.symbol_id for a, b in self.kept.items() if a.name == b.name
        }
        self.text = text
        self.lost = lost
        self.sites: dict[tuple[_Caller, str], list[int]] = {}
        for s in sites:
            self.sites.setdefault((self.now.unit(s.caller, s.line), s.name), []).append(s.line)
        # an include writes the whole name of its template, `chart.name`
        self.whole = {name for _, name in self.sites if "." in name}
        self.declined = {
            (self._now_of(self.was.unit(s.caller, s.line), s.line), s.name): s for s in declined
        }
        self.groups: dict[tuple[str, _Caller, str], _Group] = {}
        self.edges: list[OverlayEdge] = []
        self.changes: list[OverlayChange] = []
        self.misses: list[CallSite] = []
        self.bound: set[tuple[str, int]] = set()  # (name as written, line) of the calls kept
        self.moved: list[tuple[int, int]] = []  # (indexed line, sent line) of the calls kept

    def _now_of(self, was: _Caller, line: int) -> _Caller | None:
        """The caller's form in the sent text, None when it is gone."""
        if not isinstance(was, str):
            return self.kept.get(was)
        return self.path if was == self.was.path else self.now.spelled(was, line) or was

    def _followed(self, r: Mapping[str, Any]) -> Mapping[str, Any]:
        """The row, with a target that moved along with the file under its name now."""
        target = self.moved_along.get(norm(str(r["to_qualified_name"])))
        if target is None:
            return r
        return {**r, "to_symbol_id": target.symbol_id, "to_qualified_name": target.name}

    def _of_statement(self, r: Mapping[str, Any]) -> bool:
        return str(r["from_qualified_name"]) in self.was.statements

    def _group(self, kind: str, caller: _Caller, callee: str, was: _Caller = "") -> _Group:
        whole = norm(callee).rpartition("::")[2]
        name = whole if whole in self.whole else bare(callee)
        group = self.groups.setdefault((kind, caller, name), _Group(kind, caller, name, was))
        group.callees.add(callee)
        return group

    def add_rows(
        self, rows: Iterable[Mapping[str, Any]], twins: Iterable[Mapping[str, Any]]
    ) -> None:
        stood_for: dict[tuple[str, str, str, int], set[str]] = {}
        for t in map(self._followed, twins):
            stood_for.setdefault(_twin_key(t), set()).add(str(t["to_qualified_name"]))
        rows = sorted(map(self._followed, rows), key=lambda r: int(r["line"]))
        # in a script the function around a statement has the same rows as the statement
        in_sql = {_reference(r) for r in rows if self._of_statement(r)}
        for r in rows:
            line, callee = int(r["line"]), str(r["to_qualified_name"])
            was = self.was.caller_of(r)
            now = self._now_of(was, line)
            if now is None:
                self._remove(r)
                continue
            kind = f"{_SQL if _reference(r) in in_sql else ''}{r['edge_kind']}"
            group = self._group(kind, now, callee, was)
            named = stood_for.get(_twin_key(r), set())
            # another call of the line, to a namesake, is a twin by its key alone
            callees = {callee, *([n for n in named if same_name(n, callee)] or named)}
            here = group.calls[bisect_left(group.calls, line, key=lambda c: c.line) :]
            same = next((c for c in here if any(map(c.calls, callees))), None)
            if same is None:
                group.calls.append(_Call(line, [r], callees, bool(named)))
            else:
                same.rows.append(r)
                same.callees |= callees
                same.by_parser |= bool(named)

    def add_parsed(self, parsed: Iterable[OverlayEdge]) -> None:
        for e in sorted(parsed, key=lambda e: e.line):
            caller = self.now.unit(norm(e.from_qualified_name), e.line)
            self._group(e.edge_kind, caller, e.to_qualified_name).parsed.append(e)

    def settle(self, conversions: Iterable[tuple[str, str, int]]) -> None:
        """Find each call of a group in the sent text: at an import in its function, then by a
        parsed edge of its target, then by one the parser is not sure of, then by a call site
        no edge uses, then by its name on a line, last at a site that does not write its name.
        A call not found is removed; a parsed edge left over is new."""
        converted = set()
        reserved: dict[tuple[_Caller, str], list[int]] = {}
        for caller, target, line in conversions:
            unit = self.now.unit(caller, line)
            converted.add((unit, target))
            reserved.setdefault((unit, bare(target)), []).append(line)
        for group in self.groups.values():
            self._keep_imports(group)
            for target in dict.fromkeys(e.to_qualified_name for e in group.parsed):
                edges = [e for e in group.parsed if e.to_qualified_name == target]
                calls = [c for c in group.calls if c.calls(target)]
                if self.lost.isdisjoint(e.to_symbol_id for e in edges):
                    calls = self._not_lost(calls)
                self._answer(group, calls, edges)
            self._answer(
                group,
                self._not_lost(group.calls),  # its target is known better than a guess
                [e for e in group.parsed if e.confidence < SURE],
            )
            sites = reserved.get((group.caller, group.name)) if group.kind == "calls" else None
            if sites and group.calls:
                self._remove_conversions(group, converted)
            # once each: two functions can import it under one name, or under its own
            names = dict.fromkeys((group.name, *self.text.aliases.get(group.name, ())))
            self._look_for(group, list(names), sites)
            if group.calls and (defaults := self._default_names(group)):
                self._look_for(group, defaults)
        self._place_unnamed()
        for group in self.groups.values():
            for call in group.calls:
                for r in call.rows:
                    self._remove(r)
            for e in group.parsed:
                self._add(e, group)

    def _remove_conversions(self, group: _Group, converted: set[tuple[_Caller, str]]) -> None:
        """A real call such as d.Size(n) can already have matched a parsed edge.
        The remaining rows cannot use a Go conversion Size(n) as evidence of a call."""
        for call in group.calls:
            keep = []
            for row in call.rows:
                if (group.caller, str(row["to_qualified_name"])) in converted:
                    self._remove(row)
                else:
                    keep.append(row)
            call.rows = keep
        group.calls = [call for call in group.calls if call.rows]

    def _keep_imports(self, group: _Group) -> None:
        """Place the rows the compiler writes where a function imports what it calls. Such a
        row stands for no parser row, names a definition of a module and comes before those of
        the calls, so the first ones go to the imports. With fewer imports than targets, the
        rows of the parser's target go first: one of two imports of the name can be gone. When
        the parser binds the name to another definition only, the import has changed and no row
        is placed."""
        if group.kind != "calls":
            return
        around, caller = self.now.function_at, group.caller
        lines = [n for n in self._imports.get(group.name, ()) if around(n) == caller]
        sure = {e.to_qualified_name for e in group.parsed if e.confidence >= SURE}
        if not lines or (sure and not any(c.calls(t) for c in group.calls for t in sure)):
            return
        rows = [c for c in group.calls if not c.by_parser and all(map(_of_module, c.callees))]
        if len({t for c in rows for t in c.callees}) > len(lines):
            rows = [c for c in rows if any(map(c.calls, sure))] or rows
        for call, line in zip(rows, lines, strict=False):
            self._found(group, call, line)

    @cached_property
    def _imports(self) -> dict[str, list[int]]:
        return _lines_by_word(self.text.imported.split("\n"))

    def _not_lost(self, calls: list[_Call]) -> list[_Call]:
        """The calls whose target the change leaves: a namesake that stays is no removed one."""
        return [c for c in calls if self.lost.isdisjoint(str(r["to_symbol_id"]) for r in c.rows)]

    def _look_for(
        self, group: _Group, names: list[str], conversions: list[int] | None = None
    ) -> None:
        """Place the calls left at the sites, then on the lines, that hold one of `names`."""
        if group.kind == "calls":
            used = group.used()
            if conversions:
                used.update(conversions)
            sites = sorted(n for w in names for n in self.sites.get((group.caller, w), ()))
            self._place(group, group.calls, [n for n in sites if not _take(used, n)])
            self.bound.update((w, n) for w in names for n in group.used())
        if group.kind == "inherits" and self.path.endswith(".go"):
            self._keep_go_bases(group)
        elif group.calls:
            lines = self._written(group, names)
            if conversions and lines:
                # A bare T names the local type even in the signature. A method
                # value such as d.T still names the method without a call site.
                lines = [n for n in lines if (group.name, n) in self.text.go_selectors]
            self._place(group, group.calls, lines)

    def _default_names(self, group: _Group) -> list[str]:
        """The names under which the file imports the default export of a callee's module."""
        modules = {callee.partition("::")[0] for callee in group.callees}
        return [name for name, of in self._default_modules.items() if modules & of]

    @cached_property
    def _default_modules(self) -> dict[str, set[str]]:
        from server.code.domain.extract.lang_python import module_scope
        from server.code.domain.extract.lang_typescript_imports import import_candidates

        own = {name for _, _, name in self.groups}  # `other` and `load` of one module
        return {
            name: {module_scope(p) for p in import_candidates(self.path, spec)}
            for name, spec in self.text.defaults.items()
            if name not in own
        }

    @cached_property
    def _words(self) -> _Words:
        return _Words(self.text)

    def _place_unnamed(self) -> None:
        """Place the calls left of a class at the sites that do not write its name: a
        construction of a type a header declares, a call of a base's constructor, an Angular
        element. Nothing in the text tells one such site from the next, so the calls of a
        caller go in order, each to the first site its line can have moved to."""
        groups = [g for g in self.groups.values() if g.kind == "calls"]
        left = [(call, g) for g in groups for call in g.calls]
        if not left:
            return
        heirs = {
            c.name for kind, c, _ in self.groups if kind == "inherits" and isinstance(c, Definition)
        }
        used: dict[_Caller, Counter[int]] = {}  # by a constructor's edges
        for g in groups:
            if _constructor(g.callees):
                used.setdefault(g.caller, Counter()).update(g.used())
        drift = self._drift()
        for call, group in sorted(left, key=lambda c: c[0].line):
            caller, constructor = group.caller, _constructor(call.callees)
            if not constructor:  # a component is a class, whose name is capitalised
                names = [ELEMENT] if group.name[:1].isupper() else []
            elif isinstance(caller, Definition) and caller.name.rpartition("::")[0] in heirs:
                names = [CONSTRUCTION, constructor]
            else:
                names = [CONSTRUCTION]
            others = Counter(used.get(caller))
            least, most = drift(call.line)
            for n in sorted(n for w in names for n in self.sites.get((caller, w), ())):
                if not _take(others, n) and least <= n - call.line <= most:
                    self._found(group, call, n)
                    self.bound.update((w, n) for w in names)
                    used.setdefault(caller, Counter())[n] += 1
                    break

    def _drift(self) -> Callable[[int], tuple[int, int]]:
        """An indexed line -> the least and the most it can have moved: as far as the nearest
        places before and after it that both texts have, the ends of a definition or a call."""
        places = sorted(
            {
                (0, 0),
                *((a.start, b.start) for a, b in self.kept.items()),
                *((a.end, b.end) for a, b in self.kept.items()),
                *self.moved,
            }
        )

        def at(line: int) -> tuple[int, int]:
            i = bisect_left(places, (line,))
            moves = [now - was for was, now in places[max(0, i - 1) : i + 1]]
            return min(moves), max(moves)

        return at

    def _answer(self, group: _Group, calls: list[_Call], parsed: list[OverlayEdge]) -> None:
        taken = Counter(self._place(group, calls, [e.line for e in parsed]))
        answering = {id(e) for e in parsed if _take(taken, e.line)}
        group.parsed = [e for e in group.parsed if id(e) not in answering]

    def _place(self, group: _Group, calls: list[_Call], lines: list[int]) -> list[int]:
        """Pair `calls` with `lines` and keep each at its line; the lines taken."""
        left = iter(calls)
        placed = {
            next(c for c in left if c.line == was): line
            for was, line in pair_lines([c.line for c in calls], lines, group.shift)
        }
        for call, line in placed.items():
            self._found(group, call, line)
        return list(placed.values())

    def _found(self, group: _Group, call: _Call, line: int) -> None:
        self._keep(call, line, group)
        self.moved.append((call.line, line))
        group.calls.remove(call)
        group.lines.append(line)

    def _written(self, group: _Group, names: list[str]) -> list[int]:
        """The lines of the caller's own text that hold one of `names` and no edge of the
        group."""
        caller = group.caller
        if isinstance(caller, str):
            start, end = 1, len(self._words.lines)
        elif group.kind == "overrides":  # a method does not write what it overrides
            return [call.line + group.shift for call in group.calls]
        elif not (self.text.code or self.text.quoted):
            return []  # a lane without a syntax tree
        else:
            start, end = self._words.decorated(caller.start), caller.end
        quoted = group.kind.startswith(_SQL)
        held = {n for w in names for n in self._words.holding(w, start, end, quoted=quoted)}
        held -= group.used().keys()
        held -= {n for w in names for n in self.now.starts_of(w)}  # its own definition
        if isinstance(caller, str) or caller.kind not in _FUNCTIONS:
            held = {n for n in held if self.now.function_at(n) is None}
        return sorted(held)

    def _keep_go_bases(self, group: _Group) -> None:
        """Keep the rows from a Go type to its bases, on the type's line or, for a type of
        another file, on the interface's. A type writes what it embeds, and not the interfaces
        it satisfies: a row goes only with its embedding."""
        caller, was = group.caller, group.was
        if isinstance(caller, str):
            for call in [*group.calls]:
                base = self.now.spelled(norm(str(call.rows[0]["to_qualified_name"])), call.line)
                if base is not None:
                    self._found(group, call, base.start)
            return
        # a call each: two namesakes on the type's line can share one
        group.calls = [
            _Call(c.line, [r], {norm(str(r["to_qualified_name"]))}, by_parser=False)
            for c in group.calls
            for r in c.rows
        ]
        # The parser binds a base of the type's own package, which each tier spells its own way.
        # In a package that was renamed or moved, that base is another definition.
        if self.was.scope == self.now.scope:
            own = [c for c in group.calls if _in_one_package(c.rows[0])]
            self._answer(group, own, group.parsed)
        embedded = was.embeds if isinstance(was, Definition) else frozenset()
        left = [e for e in embedded - caller.embeds if bare(e) == group.name]
        # an alias whose import left with the embedding names no row
        gone = (self._embedded(group, left) or group.calls) if left else []
        stay = self._embedded(group, caller.embeds)
        for call in [c for c in group.calls if c in stay or c not in gone]:
            self._found(group, call, call.line + group.shift)

    def _embedded(self, group: _Group, embeds: Iterable[str]) -> list[_Call]:
        """The calls of `group` to one of `embeds`, by the package's name in the file or in its
        import path."""
        names = {*embeds}
        for package, _, name in [e.rpartition("::") for e in embeds]:
            names.add(f"{self.text.packages.get(package, package)}::{name}")
        return [c for c in group.calls if any(map(c.calls, names))]

    def _keep(self, call: _Call, line: int, group: _Group) -> None:
        """The call's rows at `line`, with the index's ids and names. A caller the change
        renames, or a file it moves, goes by its new ones, which a walk from it starts at."""
        caller, was = group.caller, group.was
        renamed: tuple[str, str] | None = None  # (id, name)
        if isinstance(caller, Definition) and isinstance(was, Definition):
            if caller.name != was.name:
                renamed = caller.symbol_id, caller.name
        elif caller == self.path != was:
            renamed = file_symbol_id(self.path), self.path
        for r in call.rows:
            edge = _edge_of(r, self.path, line)
            if renamed is not None and not self._of_statement(r):
                edge = replace(edge, from_symbol_id=renamed[0], from_qualified_name=renamed[1])
            self.edges.append(edge)
            if line != call.line:
                self._change("moved", edge, call.line)

    def _remove(self, r: Mapping[str, Any]) -> None:
        line = int(r["line"])
        self._change("removed", _edge_of(r, self.was.path, line), line)

    def _add(self, e: OverlayEdge, group: _Group) -> None:
        """A parsed edge no row answers to. A call the parser guesses by name, and the index
        declined with more to go on, stays declined."""
        declined = self.declined.get((group.caller, group.name)) if e.confidence < SURE else None
        if declined is not None:
            caller = norm(e.from_qualified_name)
            self.misses.append(replace(declined, caller=caller, line=e.line))
            return
        edge = replace(
            e,
            from_symbol_id=self._index_id(e.from_qualified_name, e.from_symbol_id),
            to_symbol_id=self._index_id(e.to_qualified_name, e.to_symbol_id),
        )
        self.edges.append(edge)
        self._change("added", edge, 0)

    def _index_id(self, name: str, symbol_id: str) -> str:
        return self.indexed.get((norm(name), symbol_id), symbol_id)

    def _change(self, change: _Change, e: OverlayEdge, was_line: int) -> None:
        if e.edge_kind == "calls":
            self.changes.append(
                OverlayChange(
                    change=change,
                    path=e.path,
                    line=e.line,
                    was_line=was_line,
                    caller=e.from_qualified_name,
                    callee=e.to_qualified_name,
                    from_id=e.from_symbol_id,
                    to_id=e.to_symbol_id,
                )
            )


def _edge_of(r: Mapping[str, Any], path: str, line: int) -> OverlayEdge:
    """An index row as an edge of the sent text, at `line` of it."""
    return OverlayEdge(
        edge_kind=str(r["edge_kind"]),
        from_symbol_id=str(r["from_symbol_id"]),
        to_symbol_id=str(r["to_symbol_id"]),
        from_qualified_name=str(r["from_qualified_name"]),
        to_qualified_name=str(r["to_qualified_name"]),
        path=path,
        line=line,
        confidence=float(r["confidence"]),
    )


def _in_one_package(r: Mapping[str, Any]) -> bool:
    """Whether a Go row's two ends are in one package."""
    ends = str(r["from_qualified_name"]), str(r["to_qualified_name"])
    return len({name.partition("::")[0] for name in ends}) == 1


def _reference(r: Mapping[str, Any]) -> tuple[str, str, int]:
    """What the rows of one reference agree on, whoever its caller is."""
    return str(r["edge_kind"]), str(r["to_symbol_id"]), int(r["line"])


def _take(counts: Counter[int], line: int) -> bool:
    """Whether `counts` still holds `line`; takes one of it."""
    if counts[line] <= 0:
        return False
    counts[line] -= 1
    return True


def _twin_key(r: Mapping[str, Any]) -> tuple[str, str, str, int]:
    """What a compiler row and the parser row it stands for agree on (`prefer_scip_edges`)."""
    return (
        str(r["edge_kind"]),
        bare(str(r["from_qualified_name"])),
        bare(str(r["to_qualified_name"])),
        int(r["line"]),
    )


def merge_file(
    path: str,
    *,
    rows: Iterable[Mapping[str, Any]],
    twins: Iterable[Mapping[str, Any]],
    parsed: Iterable[OverlayEdge],
    sites: Iterable[CallSite],
    missed: Iterable[CallSite],
    declined: Iterable[CallSite],
    was: Iterable[Definition],
    now: Iterable[Definition],
    text: SentText,
    lost: frozenset[str] = frozenset(),
    was_path: str = "",
    conversions: Iterable[tuple[str, str, int]] = (),
) -> FileMerge:
    """The edges of one changed file as its sent text has them, and what changed.

    `rows` are the index edges that answer for the file and `twins` its parser-tier ones;
    `parsed` the edges bound from the sent text, `sites` every call in it and `missed` the
    calls the extractor declined; `declined` the calls the index declined; `was` and `now`
    the parser's definitions of the indexed and the sent text; `text` the sent text, empty
    for a deleted file; `lost` the ids of the definitions the change removes; `was_path` the
    path the index holds the file under, when the change moves it."""
    merge = _Merge(
        path,
        was_path or path,
        was=was,
        now=now,
        text=text,
        sites=sites,
        declined=declined,
        lost=lost,
    )
    merge.add_rows(rows, twins)
    merge.add_parsed(parsed)
    merge.settle(conversions)
    merge.misses += [m for m in missed if (m.name, m.line) not in merge.bound]
    return FileMerge(
        edges=tuple(merge.edges),
        changes=tuple(sorted(merge.changes, key=lambda c: (c.line, c.callee))),
        misses=tuple(merge.misses),
    )


# What ends the name of a Go file that is built for one platform (`open_linux_arm64.go`)
_GO_PLATFORMS = frozenset(
    "aix android darwin dragonfly freebsd hurd illumos ios js linux nacl netbsd openbsd plan9"
    " solaris wasip1 windows zos 386 amd64 arm arm64 loong64 mips mips64 mips64le mipsle ppc64"
    " ppc64le riscv64 s390x wasm".split()
)


def build_constrained(path: str, defs: Iterable[Mapping[str, Any]]) -> bool:
    """Whether only some builds of its package have the Go file whose definitions the index
    rows `defs` are. The files of the other builds can define the same names, and a Go name
    holds no file: the index has one path for all that agree in signature too."""
    name = path.rpartition("/")[2]
    if not name.endswith(".go"):
        return False
    _, *tags = name.partition(".")[0].removesuffix("_test").split("_")
    if tags and tags[-1] in _GO_PLATFORMS:
        return True
    # the parser writes a file's `//go:build` line into its signatures
    return any("[go:build " in str(r["signature"]) for r in defs)


def lost_definitions(
    parser: Iterable[Mapping[str, Any]],
    compiler: Iterable[Mapping[str, Any]],
    sent: Collection[str],
) -> list[tuple[str, str]]:
    """(qualified name, id) of the indexed definitions of a changed file that the change
    removes: the parser's whose name is not in `sent`, the names every sent file defines,
    and the compiler's that stand on one of those. The tiers can name one definition
    differently, so a compiler's name alone never decides, and one that stands on no parser
    definition stays. Nothing calls an SQL statement."""
    lost: list[tuple[str, str]] = []
    stands_on: dict[str, list[tuple[int, int, bool]]] = {}
    for r in parser:
        if r["kind"] == STATEMENT_KIND:
            continue
        name = norm(str(r["qualified_name"]))
        removed = name not in sent
        if removed:
            lost.append((str(r["qualified_name"]), str(r["symbol_id"])))
        span = (int(r["start_line"]), int(r["end_line"]), removed)
        stands_on.setdefault(bare(name), []).append(span)
    for r in compiler:
        line = int(r["start_line"])
        around = [
            t for t in stands_on.get(bare(str(r["qualified_name"])), ()) if t[0] <= line <= t[1]
        ]
        if around and min(around, key=lambda t: t[1] - t[0])[2]:
            lost.append((str(r["qualified_name"]), str(r["symbol_id"])))
    return lost
