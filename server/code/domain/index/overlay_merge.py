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
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from server.code.domain.extract.spans import last_span_at
from server.core.ttl_cache import memo

SURE = 0.8  # from this confidence the parser bound a call inside its own file or class
# not a setting: the calls on one side of an exact pairing, whose cost is the product of the
# two; more are paired in order
PAIR_MAX = 64

_FUNCTIONS = frozenset({"function", "method", "test"})
_CLASSES = frozenset({"class", "struct"})
# A constructor under the name its language gives it; the source writes the class's
_CONSTRUCTORS = frozenset({"constructor", "__init__", "__new__", "__construct", "<init>"})
_SEPARATOR = re.compile(r"::|[./#]")
_OPERATOR = re.compile(r"operator(\W.*)")
_COMMENT = re.compile(r"\s*(?://|#(?!\[)|/\*|\*|--|<!--)")
# One that this line leaves open; a glob (`src/**/*.ts`) has no space before it
_BLOCK_COMMENT = re.compile(r"(?:^|\s)/\*(?!.*\*/)")
# `import(` is TypeScript's expression, not a declaration
_IMPORT = re.compile(
    r"\s*(?:import\b(?!\()|from\s+\S+\s+import\b|(?:use|using|package)\s|export\b.*\bfrom\b"
    r"|(?:const|let|var)\s.*\brequire\()"
)
_ALIAS = re.compile(r"([\w$]+)\s+as\s+([\w$]+)")
_WORD = re.compile(r"[\w$]+")
_TEXT_BLOCK = re.compile(r"\"{3}|'{3}")
# One that interpolates nothing: `f"{load()}"` calls
_STRING = re.compile(r'"[^"\\{$#]*"')
# The kinds an SQL statement in a string can hold
_IN_STRINGS = frozenset({"reads", "writes"})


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
            "tier": "overlay",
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
    name: str  # bare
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


@memo(maxsize=16_384)
def _segments(qualified: str) -> tuple[str, ...]:
    """The name's parts as the source writes it: a constructor is its class."""
    head, _, last = norm(qualified).rpartition("::")
    parts = (
        [*_SEPARATOR.split(head), last]
        if _OPERATOR.fullmatch(last)  # `operator/` holds a separator
        else _SEPARATOR.split(f"{head}::{last}" if head else last)
    )
    while len(parts) > 1 and (parts[-1] in _CONSTRUCTORS or parts[-1] == parts[-2]):
        parts.pop()
    return tuple(parts)


def bare(qualified: str) -> str:
    """The name a call to `qualified` is written with."""
    return _segments(qualified)[-1]


def one_target(a: str, b: str) -> bool:
    """Whether two spellings can name one definition: their last two parts agree, or all of
    the shorter one (`a.b.util::Recv.Name`, `example.com/a/b::Recv::Name`)."""
    left, right = _segments(a)[-2:], _segments(b)[-2:]
    n = min(len(left), len(right))
    return left[-n:] == right[-n:]


# ---- one text's definitions and lines ------------------------------------------


class _Definitions:
    """The definitions of one version of the file, by name and by line."""

    def __init__(self, path: str, defs: Iterable[Definition]) -> None:
        self.path = path
        self.all = sorted(defs, key=lambda d: (d.start, -d.end))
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
        return self.named(name, line) or self.function_at(line) or name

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
    else of its name, else the one new definition of its bare name (moved into a class),
    else the one new function between the same two kept neighbours (renamed)."""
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
    match(lambda d: (bare(d.name), d.kind in _FUNCTIONS), alone=True)
    for kinds in (_FUNCTIONS, _CLASSES):
        old = _gaps([d for d in was.all if d.kind in kinds], kept)
        new = _gaps([d for d in now.all if d.kind in kinds], {b: b for b in taken})
        for around, olds in old.items():
            if len(olds) == len(new.get(around, ())) == 1:
                kept[olds[0]] = new[around][0]
    return kept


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


class _Text:
    """The sent text's lines, by the words on them, those in strings apart; comment and
    import lines hold none."""

    def __init__(self, lines: Sequence[str]) -> None:
        self.lines = lines
        self.aliases: dict[str, list[str]] = {}
        self._words: dict[str, list[int]] = {}
        self._quoted: dict[str, list[int]] = {}
        self._code: list[int] = []
        in_block = False
        for n, (line, prose) in enumerate(zip(lines, _prose(lines), strict=True), start=1):
            if prose:
                for name, alias in _ALIAS.findall(line):
                    self.aliases.setdefault(name, []).append(alias)
                continue
            self._code.append(n)
            code, quoted, in_block = _split_strings(line, in_block)
            for text, words in ((code, self._words), (quoted, self._quoted)):
                for word in dict.fromkeys(_WORD.findall(text)):
                    words.setdefault(word, []).append(n)

    def decorated(self, start: int) -> int:
        """The first line of the decorators above a definition that starts at `start`."""
        while start > 1 and self.lines[start - 2].lstrip().startswith("@"):
            start -= 1
        return start

    def holding(self, name: str, start: int, end: int, *, quoted: bool) -> list[int]:
        """The code lines of `start`..`end` that hold `name` as a whole word, in a string
        only when `quoted`, or the sign of an operator."""
        if _WORD.fullmatch(name):
            return [
                n
                for words in ((self._words, self._quoted) if quoted else (self._words,))
                for found in (words.get(name, []),)
                for n in found[bisect_left(found, start) : bisect_right(found, end)]
            ]
        sign = _OPERATOR.fullmatch(name)
        text = {"()": "(", "[]": "["}.get(s := sign[1].strip(), s) if sign else name
        if _WORD.fullmatch(text):  # `operator bool`
            return self.holding(text, start, end, quoted=quoted)
        code = self._code[bisect_left(self._code, start) : bisect_right(self._code, end)]
        return [n for n in code if text in self.lines[n - 1]]


def _split_strings(line: str, in_block: bool) -> tuple[str, str, bool]:
    """(the line's code, the text of its strings, whether it ends inside a text block)."""
    code, quoted = [], []
    for i, part in enumerate(_TEXT_BLOCK.split(line)):
        if i:
            in_block = not in_block
        if in_block:
            quoted.append(part)
        else:
            code.append(_STRING.sub(" ", part))
            quoted += _STRING.findall(part)
    return " ".join(code), " ".join(quoted), in_block


def _prose(lines: Sequence[str]) -> Iterator[bool]:
    """For each line, whether it is a comment or an import, one that spans lines included."""
    comment, depth = False, 0
    for line in lines:
        if comment:
            comment = "*/" not in line
            yield True
        elif depth > 0 or _IMPORT.match(line):
            depth = max(0, depth + sum((c in "({") - (c in ")}") for c in line))
            yield True
        else:
            comment = _BLOCK_COMMENT.search(line) is not None
            yield _COMMENT.match(line) is not None


# ---- pairing -------------------------------------------------------------------

_FAR = 1 << 60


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


_Caller = Definition | str  # str: the file's path, or a unit the parse has no definition of


@dataclass(slots=True)
class _Group:
    """The rows and parsed edges of one kind, from one caller, to one bare name."""

    kind: str
    caller: _Caller  # in the sent text
    name: str
    was: _Caller  # the indexed caller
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
        *,
        was: Iterable[Definition],
        now: Iterable[Definition],
        lines: Sequence[str],
        sites: Iterable[CallSite],
        declined: Iterable[CallSite],
    ) -> None:
        self.path = path
        self.was, self.now = _Definitions(path, was), _Definitions(path, now)
        self.kept = _counterparts(self.was, self.now)
        # a sent definition -> the id the index holds it under, which its callers point at
        self.indexed = {
            (b.name, b.symbol_id): a.symbol_id for a, b in self.kept.items() if a.name == b.name
        }
        self.text = _Text(lines)
        self.sites: dict[tuple[_Caller, str], list[int]] = {}
        for s in sites:
            self.sites.setdefault((self.now.unit(s.caller, s.line), s.name), []).append(s.line)
        self.declined = {
            (self._now_of(self.was.unit(s.caller, s.line), s.line), s.name): s for s in declined
        }
        self.groups: dict[tuple[str, _Caller, str], _Group] = {}
        self.edges: list[OverlayEdge] = []
        self.changes: list[OverlayChange] = []
        self.misses: list[CallSite] = []
        self.bound: set[tuple[str, int]] = set()  # (name as written, line) of the calls kept

    def _now_of(self, was: _Caller, line: int) -> _Caller | None:
        """The caller's form in the sent text, None when it is gone."""
        return self.now.spelled(was, line) or was if isinstance(was, str) else self.kept.get(was)

    def _group(self, kind: str, caller: _Caller, callee: str, was: _Caller = "") -> _Group:
        name = bare(callee)
        return self.groups.setdefault((kind, caller, name), _Group(kind, caller, name, was))

    def add_rows(
        self, rows: Iterable[Mapping[str, Any]], twins: Iterable[Mapping[str, Any]]
    ) -> None:
        stood_for: dict[tuple[str, str, str, int], set[str]] = {}
        for t in twins:
            stood_for.setdefault(_twin_key(t), set()).add(str(t["to_qualified_name"]))
        for r in sorted(rows, key=lambda r: int(r["line"])):
            line, callee = int(r["line"]), str(r["to_qualified_name"])
            was = self.was.caller_of(r)
            now = self._now_of(was, line)
            if now is None:
                self._remove(r)
                continue
            group = self._group(str(r["edge_kind"]), now, callee, was)
            callees = {callee, *stood_for.get(_twin_key(r), ())}
            here = group.calls[bisect_left(group.calls, line, key=lambda c: c.line) :]
            same = next((c for c in here if _share_target(c.callees, callees)), None)
            if same is None:
                group.calls.append(_Call(line, [r], callees))
            else:
                same.rows.append(r)
                same.callees |= callees

    def add_parsed(self, parsed: Iterable[OverlayEdge]) -> None:
        for e in sorted(parsed, key=lambda e: e.line):
            caller = self.now.unit(norm(e.from_qualified_name), e.line)
            self._group(e.edge_kind, caller, e.to_qualified_name).parsed.append(e)

    def settle(self) -> None:
        """Find each call of a group in the sent text: by a parsed edge of its target, then
        by one the parser is not sure of, then by a call site no edge uses, then by its
        name on a line. A call not found is removed; a parsed edge left over is new."""
        for group in self.groups.values():
            for target in dict.fromkeys(e.to_qualified_name for e in group.parsed):
                self._answer(
                    group,
                    [c for c in group.calls if _share_target(c.callees, (target,))],
                    [e for e in group.parsed if e.to_qualified_name == target],
                )
            self._answer(group, group.calls, [e for e in group.parsed if e.confidence < SURE])
            names = [group.name, *self.text.aliases.get(group.name, ())]
            if group.kind == "calls":
                used = group.used()
                sites = sorted(n for w in names for n in self.sites.get((group.caller, w), ()))
                self._place(group, group.calls, [n for n in sites if not _take(used, n)])
                self.bound.update((w, n) for w in names for n in group.used())
            if group.calls:
                self._place(group, group.calls, self._written(group, names))
            for call in group.calls:
                for r in call.rows:
                    self._remove(r)
            for e in group.parsed:
                self._add(e, group)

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
            self._keep(call, line, group)
        group.calls = [c for c in group.calls if c not in placed]
        group.lines += placed.values()
        return list(placed.values())

    def _written(self, group: _Group, names: list[str]) -> list[int]:
        """The lines of the caller's own text that hold one of `names` and no edge of the
        group."""
        caller = group.caller
        if isinstance(caller, str):
            start, end = 1, len(self.text.lines)
        elif group.kind == "inherits" and self.path.endswith(".go"):
            return [caller.start]  # a Go type does not write the interfaces it satisfies
        else:
            start, end = self.text.decorated(caller.start), caller.end
        quoted = group.kind in _IN_STRINGS
        held = {n for w in names for n in self.text.holding(w, start, end, quoted=quoted)}
        held -= group.used().keys()
        if group.kind == "calls":
            held -= {n for w in names for n in self.now.starts_of(w)}  # its own definition
        if isinstance(caller, str) or caller.kind not in _FUNCTIONS:
            held = {n for n in held if self.now.function_at(n) is None}
        return sorted(held)

    def _keep(self, call: _Call, line: int, group: _Group) -> None:
        """The call's rows at `line`, with the index's ids and names. A caller the sent text
        renames goes by its new ones, which a walk from it starts at."""
        caller, was = group.caller, group.was
        for r in call.rows:
            edge = _edge_of(r, self.path, line)
            if not isinstance(caller, str) and not isinstance(was, str) and caller.name != was.name:
                edge = replace(
                    edge, from_symbol_id=caller.symbol_id, from_qualified_name=caller.name
                )
            self.edges.append(edge)
            if line != call.line:
                self._change("moved", edge, call.line)

    def _remove(self, r: Mapping[str, Any]) -> None:
        line = int(r["line"])
        self._change("removed", _edge_of(r, self.path, line), line)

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


def _take(counts: Counter[int], line: int) -> bool:
    """Whether `counts` still holds `line`; takes one of it."""
    if counts[line] <= 0:
        return False
    counts[line] -= 1
    return True


def _share_target(left: Iterable[str], right: Collection[str]) -> bool:
    return any(one_target(a, b) for a in left for b in right)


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
    lines: Sequence[str],
) -> FileMerge:
    """The edges of one changed file as its sent text has them, and what changed.

    `rows` are the index edges that answer for the file and `twins` its parser-tier ones;
    `parsed` the edges bound from the sent text, `sites` every call in it and `missed` the
    calls the extractor declined; `declined` the calls the index declined; `was` and `now`
    the parser's definitions of the indexed and the sent text; `lines` the sent text, none
    for a deleted file."""
    merge = _Merge(path, was=was, now=now, lines=lines, sites=sites, declined=declined)
    merge.add_rows(rows, twins)
    merge.add_parsed(parsed)
    merge.settle()
    merge.misses += [m for m in missed if (m.name, m.line) not in merge.bound]
    return FileMerge(
        edges=tuple(merge.edges),
        changes=tuple(sorted(merge.changes, key=lambda c: (c.line, c.callee))),
        misses=tuple(merge.misses),
    )


def lost_definitions(
    parser: Iterable[Mapping[str, Any]],
    compiler: Iterable[Mapping[str, Any]],
    sent: Collection[str],
) -> list[tuple[str, str]]:
    """(qualified name, id) of the indexed definitions of a changed file that the change
    removes: the parser's whose name is not in `sent`, the names every sent file defines,
    and the compiler's that stand on one of those. The tiers can name one definition
    differently, so a compiler's name alone never decides, and one that stands on no parser
    definition stays."""
    lost: list[tuple[str, str]] = []
    stands_on: dict[str, list[tuple[int, int, bool]]] = {}
    for r in parser:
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
