"""Choose a bounded local read after a host has selected implementation files."""

from __future__ import annotations

import math
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from itertools import groupby, product
from typing import TYPE_CHECKING, NamedTuple

from loom.file_links import _DIRECTION
from loom.file_options import _items, _nodes, _text
from loom.file_passage_terms import (
    _CALLEE,
    _PLACEHOLDER,
    _QUALIFIED_NAME,
    _ROUTINES,
    _invocation,
    _literal_placeholders,
    _placeholder_group,
    _placeholders,
    _query_words,
    _root,
    _tokens,
)
from loom.file_selection import repository_path
from loom.file_sources import _FILE_BYTES

if TYPE_CHECKING:
    from tree_sitter import Node

_LINES = 96
_BYTES = 4800
_SHORT = 32
_IDENTIFIERS = ("identifier", "property_identifier", "field_identifier", "type_identifier")
_DECLARATIONS = {
    "function_definition",
    "function_declaration",
    "generator_function_declaration",
    "method_definition",
    "method_declaration",
    "constructor_declaration",
}
_Links = dict[tuple[str, int], set[tuple[str, int]]]
_CALL = re.compile(r"([\w$.:]+)\s*\(")
_QUOTED = re.compile(r"""([`'"])([^\s`'"]+)\1""")


class ReadingRange(NamedTuple):
    """One continuous span in the supplied file. Both ends are one-based and inclusive."""

    path: str
    start_line: int
    end_line: int


class _Window(NamedTuple):
    path: str
    lines: tuple[int, ...]
    weights: dict[str, float]
    anchor: int
    declaration: int | None = None
    routine: Node | None = None
    required: tuple[int, ...] = ()


def _ranges(path: str, numbers: set[int]) -> Iterator[ReadingRange]:
    for _, rows in groupby(enumerate(sorted(numbers)), key=lambda pair: pair[1] - pair[0]):
        run = [i for _, i in rows]
        yield ReadingRange(path, run[0] + 1, run[-1] + 1)


def _docstring(node: Node, lines: list[str]) -> range:
    body = node.child_by_field_name("body")
    if body is None or not body.named_child_count:
        return range(0)
    first = body.named_child(0)
    if first is None or first.type != "expression_statement":
        return range(0)
    value = first.named_child(0)
    if value is None or value.type != "string":
        return range(0)
    # An interpolated string can execute calls inside its braces.
    if any(child.type == "interpolation" for child in value.named_children):
        return range(0)
    lo, hi = value.start_point.row, value.end_point.row
    # Leave the lines alone when either boundary shares a line with code.
    if (
        lines[lo].encode()[: value.start_point.column].strip()
        or lines[hi].encode()[value.end_point.column :].strip()
    ):
        return range(0)
    return range(lo, hi + 1)


class _Section(NamedTuple):
    first: int
    end: int
    declaration: int | None = None
    omit: range = range(0)
    routine: Node | None = None


def _sections(path: str, root: Node | None, lines: list[str]) -> Iterator[_Section]:
    cursor = 0
    if root is not None:
        stack = [root]
        while stack:
            node = stack.pop()
            if node.type not in _ROUTINES:
                stack.extend(reversed(node.named_children))
                continue
            a, b = node.start_point.row, node.end_point.row + 1
            if a < cursor or b > len(lines):
                continue
            # Adjacent documentation can describe an action in different words.
            start = a
            while (
                start > cursor
                and a - start < 4
                and lines[start - 1].lstrip().startswith(("//", "#"))
            ):
                start -= 1
            if cursor < start:
                yield _Section(cursor, start)
            yield _Section(
                start,
                b,
                a,
                _docstring(node, lines) if path.endswith(".py") else range(0),
                node,
            )
            cursor = b
    if cursor < len(lines):
        yield _Section(cursor, len(lines))


def _words(line: str) -> set[str]:
    return {word for word, _ in _tokens(line, {})}


def _related(
    roots: dict[str, Node | None], matches: dict[str, list[set[str]]], question: str
) -> tuple[_Links, set[tuple[str, int]]]:
    """Use a unique spelling to find lines to inspect. It cannot prove dispatch."""
    defs: dict[str, list[tuple[str, int]]] = defaultdict(list)
    calls: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for path, root in roots.items():
        if root is None:
            continue
        for node in _nodes(root, *_ROUTINES, *_IDENTIFIERS):
            if node.type in _ROUTINES:
                name = _text(node.child_by_field_name("name"))
                if name:
                    defs[name].append((path, node.start_point.row))
            elif _invocation(node):
                calls[_text(node)].append((path, node.start_point.row))
    # Only carry original query evidence by one hop.
    hints = set()
    links: _Links = defaultdict(set)
    for name, sites in calls.items():
        if len(defs.get(name, ())) != 1 or len(sites) > 8:
            continue
        target, n = defs[name][0]
        for caller, i in sites:
            if (caller, i) != (target, n):
                links[caller, i].add((target, n))
                links[target, n].add((caller, i))
            if caller == target:
                continue
            if any(matches[target][n : n + 12]) or any(matches[caller][max(0, i - 6) : i + 7]):
                hints.add((caller, i, name))
                hints.add((target, n, name))
    for path, line, name in hints:
        if line < len(matches[path]):
            matches[path][line].add("call:" + name)
    # In a relationship question, keep selected calls to a bare name even
    # when a common or ambiguous target did not influence the ranking.
    names = _spellings(question)
    if not _DIRECTION.search(question) and not any(s.lower() == "callers" for s in names):
        return links, set()
    named_calls = {site for name in names for site in calls.get(name, ())}
    return links, named_calls


def _windows(
    path: str,
    root: Node | None,
    lines: list[str],
    matches: list[set[str]],
    *,
    whole: bool,
    question: str,
) -> Iterator[_Window]:
    names = _placeholders(question)
    _, group = _placeholder_group(root, lines, names)
    # A short file still has to contain the group when the question has no other terms.
    if whole and _query_words(question, names):
        terms = {term for part in matches for term in part}
        yield _Window(
            path,
            tuple(range(len(lines))),
            dict.fromkeys(terms, 1.0),
            group[0] if group else max(range(len(lines)), key=lambda n: len(matches[n])),
            required=group,
        )
        return
    # The substitutions are one piece of evidence even across a window boundary.
    for i in group:
        matches[i].update("@" + name for name in names)
    for first, end, declaration, omit, routine in _sections(path, root, lines):
        indexes = [i for i in range(first, end) if i not in omit]
        if not indexes:
            continue
        # A match in the description should lead to the implementation.
        summary = {term for i in omit for term in matches[i]}
        for start in range(0, len(indexes), 9):
            ns = indexes[start : start + 23] if len(indexes) > _SHORT else indexes
            last = ns[-1] == indexes[-1]
            required = group if group and not set(group).isdisjoint(ns) else ()
            if required:
                ns = sorted(set(ns).union(required))
            hits: dict[str, float] = {}
            for n in ns:
                weight = 0.35 if lines[n].lstrip().startswith(("#", "//", "/*")) else 1.0
                for word in matches[n]:
                    hits[word] = hits.get(word, 0.0) + weight
            if not start:
                for word in summary:
                    hits[word] = hits.get(word, 0.0) + 0.6
            if hits:
                peak = required[0] if required else max(ns, key=lambda n: len(matches[n]))
                if declaration is not None and declaration not in ns:
                    ns = [declaration, *ns]
                    if not required and declaration in group:
                        required = group
                        ns = sorted(set(ns).union(required))
                yield _Window(path, tuple(ns), hits, peak, declaration, routine, required)
            if last:
                break


def _checks(routine: Node, matches: list[set[str]], literals: set[str]) -> dict[Node, set[str]]:
    """Match leaves of each condition, including continuations but excluding comments."""
    checks: dict[Node, set[str]] = defaultdict(set)
    stack: list[tuple[Node, Node | None]] = [(child, None) for child in routine.named_children]
    while stack:
        node, test = stack.pop()
        if node.is_extra or node.type in _ROUTINES:
            continue
        if test is not None and not node.named_child_count:
            spelling = _text(node)
            words = matches[node.start_point.row] & _words(spelling)
            if node.type.endswith("identifier") and spelling in literals:
                words.add(spelling)
            if words:
                checks[test].update(words)
            continue
        condition = node.child_by_field_name("condition")
        if condition is None and node.type in ("conditional_expression", "if_clause"):
            # Python gives the test no field name. Inline expressions put
            # a result on each side of it. A filter holds only the test.
            children = _items(node)
            if children:
                condition = children[len(children) // 2]
        for child in node.named_children:
            stack.append((child, child if child == condition else test))
    return checks


def _routine_name(routine: Node) -> str:
    name = routine.child_by_field_name("name")
    parent = routine.parent
    if name is None and parent and parent.child_by_field_name("value") == routine:
        name = parent.child_by_field_name("name")
    return _text(name)


def _spellings(question: str) -> set[str]:
    # Preserve identifier spelling even when ranking splits or skips the name.
    text = "".join(c if c == "$" or ("a" + c).isidentifier() else " " for c in question)
    return set(text.split())


def _check_lines(conditions: tuple[Node, ...], *, controls: bool) -> set[int]:
    rows: set[int] = set()
    for test in conditions:
        node = test
        if controls:
            owner = test.parent
            # Python filters and Go loop headers leave the action in their parent.
            if owner is not None and owner.type in ("if_clause", "for_clause"):
                owner = owner.parent
            if owner is None or owner.type in _ROUTINES:
                continue
            node = owner
        span = range(node.start_point.row, node.end_point.row + 1)
        if len(span) > _LINES:
            return set()
        rows.update(span)
        if len(rows) > _LINES:
            return set()
    return rows


class _Focus(NamedTuple):
    routine: Node
    control_lines: set[int] | None


def _focus(windows: list[_Window], matches: list[set[str]], question: str) -> _Focus | None:
    """Find a single routine with matching checks that span multiple windows."""
    routines = {w.routine for w in windows if w.routine is not None}
    if not routines:
        return None
    explicit = set(_CALL.findall(question))
    explicit.update(value.removesuffix("()") for _, value in _QUOTED.findall(question))
    spellings = _spellings(question)
    literals: set[str] = set()
    if explicit:
        routines = {r for r in routines if _routine_name(r) in explicit}
        if len(explicit) != 1 or len(routines) != 1:
            return None
        # An identifier omitted by ranking can still be the entire test.
        literals = {name for name in spellings - explicit if not _words(name)}
    checks = {routine: _checks(routine, matches, literals) for routine in routines}
    owners: dict[str, set[Node]] = defaultdict(set)
    for routine, guards in checks.items():
        for words in guards.values():
            for word in words:
                owners[word].add(routine)
    # Only words can identify a routine. Other evidence, including numbers,
    # can still require a second routine.
    lexical = {word: rs for word, rs in owners.items() if word[0].isalpha()}
    # A word shared by several conditions can describe the data.
    shared = {word for word, rs in lexical.items() if len(rs) > 1}
    names = explicit or {s for s in spellings if not (words := _words(s)) or not words <= shared}
    named = [r for r in routines if _routine_name(r) in names]
    if named:
        if len(named) != 1:
            return None
        only = named[0]
        if not explicit and (
            not _words(_routine_name(only)) or any(only not in rs for rs in owners.values())
        ):
            return None
        conditions = tuple(checks[only])
    else:
        distinct = {term: next(iter(rs)) for term, rs in owners.items() if len(rs) == 1}
        terms = distinct.keys() & lexical.keys()
        if len(terms) < 2 or len(set(distinct.values())) != 1:
            return None
        only = next(iter(distinct.values()))
        conditions = tuple(test for test, words in checks[only].items() if words & terms)
    if len(conditions) < 2:
        return None
    # A range can include the first line of each test and still cut off a
    # continuation or the action of a directly requested branch.
    rows = _check_lines(conditions, controls=bool(explicit))
    if not rows or any(rows.issubset(w.lines) for w in windows):
        return None
    return _Focus(only, rows if explicit else None)


def _score(w: _Window, values: dict[str, float], seen: dict[str, set[str]]) -> float:
    score = 0.0
    for term, freq in sorted(w.weights.items()):
        # A second mention usually adds little. With just one end of a possible
        # call in view, prefer the opposite end over another mention here.
        paths = seen.get(term, set())
        weight = (
            2.0
            if term.startswith("call:") and paths and w.path not in paths
            else 1 / (1 + len(paths))
        )
        score += values[term] * freq / (freq + 1) * weight
    return score / (1 + 0.012 * len(w.lines))


def _size(path: str, extra: set[int], sizes: list[int]) -> int:
    return sum(sizes[i] for i in extra) + 4 * sum(1 for _ in _ranges(path, extra))


def _fit(
    window: _Window,
    sizes: list[int],
    chosen: set[int],
    space: int,
    count: int,
    *,
    intact: bool,
) -> set[int]:
    # Charge a separator for every span. Two overlapping reads share their lines.
    extra = set(window.lines) - chosen
    if count <= 0 or space <= 0 or not extra:
        return set()
    if len(extra) * 2 < len(window.lines) and extra.isdisjoint(window.required):
        return set()
    if not window.required and window.anchor in extra and sizes[window.anchor] + 4 > space:
        return set()
    while extra:
        if len(extra) <= count and _size(window.path, extra, sizes) <= space:
            return extra
        if intact:
            return set()
        removable = extra.difference(window.required) if window.required else extra
        if not removable:
            return set()
        # When both fit, keep the declaration with a distant match.
        drop = max(
            removable,
            key=lambda i: (i != window.anchor, i != window.declaration, abs(i - window.anchor), i),
        )
        extra.remove(drop)
    return set()


def _routine_lines(
    windows: list[_Window], question: str, lines: list[str], matches: list[set[str]]
) -> set[int]:
    focus = _focus(windows, matches, question)
    if focus is None:
        return set()
    routine = focus.routine
    if focus.control_lines is not None:
        return focus.control_lines | {routine.start_point.row}
    body = range(routine.start_point.row, routine.end_point.row + 1)
    omit = _docstring(routine, lines) if windows[0].path.endswith(".py") else range(0)
    if len(body) - len(omit) > _LINES:
        return set()
    return {i for i in body if i not in omit}


class _Reservation(NamedTuple):
    size: int
    height: int
    required: tuple[int, ...] = ()


def _reservations(
    windows: list[_Window], sizes: dict[str, list[int]], budget: int
) -> dict[str, _Reservation]:
    """Prefer a complete group when each other file can still supply a match."""
    if not any(w.required for w in windows):
        return {}
    choices: dict[str, dict[bool, _Reservation]] = defaultdict(dict)
    for w in windows:
        # Only a separate, verified identifier can stand in for a companion window.
        rows = w.required or (w.lines if len(sizes) > 1 else (w.anchor,))
        cost = _Reservation(_size(w.path, set(rows), sizes[w.path]), len(rows), w.required)
        options = choices[w.path]
        group = bool(w.required)
        options[group] = min(options.get(group, cost), cost)
    # One group and one ordinary anchor per file leave at most eight plans.
    paths = sorted(choices)
    plans = product(*(choices[p].values() for p in paths))
    best = min(
        (
            plan
            for plan in plans
            if sum(c.size for c in plan) <= budget and sum(c.height for c in plan) <= _LINES
        ),
        key=lambda plan: (-sum(bool(c.required) for c in plan), sum(c.size for c in plan), plan),
        default=(),
    )
    return dict(zip(paths, best, strict=True)) if best else {}


def _identifier_rows(root: Node | None, matches: list[set[str]], markers: set[str]) -> list[int]:
    """An isolated line needs a match in code. Comments can describe another line."""
    if root is None:
        return []
    rows = set()
    marked = set()
    for node in _nodes(
        root, "identifier", "property_identifier", "field_identifier", "type_identifier", "regex"
    ):
        i = node.start_point.row
        if not matches[i]:
            continue
        if node.type == "regex":
            if not markers.isdisjoint(_literal_placeholders(node)):
                marked.add(i)
        elif _words(_text(node)) & matches[i]:
            rows.add(i)
    return sorted(rows - marked)


def _isolated_windows(
    path: str, windows: list[_Window], candidates: Iterator[int], sizes: list[int]
) -> list[_Window]:
    rows = set(candidates)
    if not rows:
        return []
    cheapest = min(rows, key=lambda i: (sizes[i], i))
    # Preserve a verified anchor when it fits. A shorter match can cost less.
    anchor = next(
        (w.anchor for w in windows if w.path == path and not w.required and w.anchor in rows),
        cheapest,
    )
    return [_Window(path, (i,), {}, i) for i in dict.fromkeys((anchor, cheapest))]


def _candidate_windows(
    roots: dict[str, Node | None],
    lines: dict[str, list[str]],
    matches: dict[str, list[set[str]]],
    question: str,
    sizes: dict[str, list[int]],
    budget: int,
) -> tuple[list[_Window], dict[str, float], bool]:
    # A short file may spend its entire share on a description before the body.
    windows: list[_Window] = []
    for p, src in lines.items():
        whole = len(src) <= min(36, _LINES // len(lines)) and sum(sizes[p]) + 4 <= budget // len(
            lines
        )
        windows.extend(_windows(p, roots[p], src, matches[p], whole=whole, question=question))
    freqs = Counter(w for part in windows for w in part.weights)
    values = {
        w: math.log1p(len(windows) / n)
        * (2.0 if w.startswith("call:") else 1.5 if w.startswith("@") else 1.0)
        for w, n in freqs.items()
    }
    # A cheaper match in any selected file can leave room for a group elsewhere.
    # Keep these alternatives unscored so the original windows win whenever they fit.
    if groups := {w.path: w.required for w in windows if w.required}:
        markers = _placeholders(question)
        for p in sorted({w.path for w in windows}):
            independent = (
                i
                for i in _identifier_rows(roots[p], matches[p], markers)
                if i not in groups.get(p, ())
                and markers.isdisjoint(_PLACEHOLDER.findall(lines[p][i]))
            )
            windows.extend(_isolated_windows(p, windows, independent, sizes[p]))
    return windows, values, bool(groups)


def _select(
    roots: dict[str, Node | None],
    lines: dict[str, list[str]],
    matches: dict[str, list[set[str]]],
    question: str,
    sizes: dict[str, list[int]],
    links: _Links | None = None,
) -> dict[str, set[int]]:
    chosen: dict[str, set[int]] = {p: set() for p in lines}
    budget = _BYTES - sum(len(p.encode()) + 1 for p in lines)
    space = budget
    count = _LINES
    windows, values, grouped = _candidate_windows(roots, lines, matches, question, sizes, budget)
    seen: dict[str, set[str]] = defaultdict(set)
    floors = _reservations(windows, sizes, budget)
    order = list(lines)
    if floors:
        order.sort(key=lambda p: (floors.get(p, _Reservation(0, 0)), p))
    adjacent: set[tuple[str, int]] = set()

    def linked(window: _Window) -> bool:
        return bool(adjacent) and any((window.path, i) in adjacent for i in window.lines)

    def priority(window: _Window) -> float:
        score = _score(window, values, seen)
        return 2 * score if linked(window) else score

    # Reserve a turn for each file before spending the balance on new terms.
    for turn, path in enumerate([*order, None, None, None, None]):
        if path is None and (not count or space < 7):
            break
        remaining = max(1, len(lines) - turn)
        share, quota = space // remaining, count // remaining
        reserved: tuple[int, ...] = ()
        if path is not None and floors:
            # Leave room for one read per file before including surrounding lines.
            cost, height, reserved = floors.pop(path, _Reservation(0, 0))
            share = min(max(share, cost), space - sum(c.size for c in floors.values()))
            quota = min(max(quota, height), count - sum(c.height for c in floors.values()))
        options = (
            w
            for w in windows
            if w.path == path
            or path is None
            and (
                any(w.path not in seen[t] for t in w.weights)
                or any(n not in chosen[w.path] for n in w.required)
                or linked(w)
            )
        )
        for w in sorted(options, key=priority, reverse=True):
            intact = grouped and len(lines) > 1 and not w.required
            # The strongest ordinary match can be far from the substitutions.
            if reserved and not w.required:
                w = w._replace(lines=w.lines + reserved, required=reserved)
            extra = _fit(w, sizes[w.path], chosen[w.path], share, quota, intact=intact)
            if extra:
                chosen[w.path].update(extra)
                for i in extra:
                    if links:
                        adjacent.update(links.get((w.path, i), ()))
                    for term in matches[w.path][i]:
                        seen[term].add(w.path)
                space -= _size(w.path, extra, sizes[w.path])
                count -= len(extra)
                break
        else:
            if path is not None:
                return {}
            break
    # Keep every selected line. Charge separators only between the final spans.
    if len(lines) == 1 and count:
        p = next(iter(lines))
        if extra := _routine_lines(windows, question, lines[p], matches[p]):
            combined = chosen[p] | extra
            for w in windows:
                if not combined.isdisjoint(w.required):
                    combined.update(w.required)
            if len(combined) <= _LINES and _size(p, combined, sizes[p]) - 4 <= budget:
                chosen[p] = combined
    return chosen


def _references(question: str, filenames: set[str]) -> set[str]:
    """Keep exact references even if splitting the words loses the distinction."""
    names = {
        s for s in _spellings(question) if "_" in s or "$" in s or any(c.isupper() for c in s[1:])
    }
    quoted = [s for _, s in _QUOTED.findall(question)]
    for name in _CALL.findall(question) + _QUALIFIED_NAME.findall(question) + quoted:
        # A supplied filename is not a reference to its stem. Keep the last
        # component in case the same spelling also names a member in the code.
        if name.rsplit("/", 1)[-1] in filenames:
            name = name.rsplit(".", 1)[-1]
        names.update(_spellings(name))
    return names


def _inline_argument(node: Node, names: set[str]) -> bool:
    """Only omit a callback with a standalone call, never a bound result."""
    parent = node.parent
    # Deeply nested calls can make every callback revisit the same ancestors.
    # Beyond four calls, keep the wider read.
    for _ in range(4):
        if parent and parent.type == "keyword_argument":
            if _text(parent.child_by_field_name("name")) in names:
                return False
            parent = parent.parent
        if not parent or parent.type not in {"arguments", "argument_list"}:
            return False
        call = parent.parent
        if not call or call.type not in _CALLEE:
            return False
        parent = call.parent
        if parent and parent.type == "expression_statement":
            return True
    return False


def _declaration_name(node: Node) -> str:
    """Only a plain declaration or a keyed Go field has a name we can check."""
    name = None
    if node.type in _DECLARATIONS:
        name = node.child_by_field_name("name")
    elif node.type == "func_literal" and node.parent and node.parent.type == "literal_element":
        pair = node.parent.parent
        if pair and pair.type == "keyed_element":
            key = pair.child_by_field_name("key")
            if key and key.named_child_count == 1:
                name = key.named_child(0)
    return _text(name) if name and name.type in _IDENTIFIERS else ""


def _drops_routine(
    root: Node | None,
    names: set[str],
    dropped: set[int],
    original: set[int],
) -> bool:
    """Check nested definitions as well as the outer sections used for ranking."""
    if not root or not dropped:
        return False
    lost = sorted(dropped)
    for node in _nodes(root, *_ROUTINES):
        start, end = node.start_point.row, node.end_point.row
        i = bisect_left(lost, start)
        if i == len(lost) or lost[i] > end:
            continue
        if node.child_by_field_name("name") is None and _inline_argument(node, names):
            continue
        name = _declaration_name(node)
        # Word splitting can hide an escaped identifier or a Unicode joiner.
        if not name or name in names or name not in _spellings(name):
            return True
        if end - start < len(original) and original.issuperset(range(start, end + 1)):
            return True
    return False


class _Bodies(NamedTuple):
    anchors: set[int]
    neighbors: list[tuple[int, set[int]]]
    protected: set[int]


def _bodies(
    path: str,
    root: Node | None,
    lines: list[str],
    matches: list[set[str]],
    picked: set[int],
    original: set[int],
    names: set[str],
) -> _Bodies:
    """Prefer complete named routines, then the one covering the most distinct terms."""
    result = _Bodies(set(), [], set())
    best: set[int] = set()
    strength = 0
    for first, end, head, omit, routine in _sections(path, root, lines):
        if head is None or routine is None:
            # A use of a constant in a routine cannot stand in for its value.
            result.protected.update(i for i in range(first, end) if i in original)
            continue
        if head not in picked and original.isdisjoint(range(head, end)):
            continue
        if not _routine_name(routine):
            result.protected.update(i for i in original if head <= i < end)
        if end - head - len(omit) > _LINES:
            continue
        body = {i for i in range(head, end) if i not in omit}
        terms = {w for i in body if i != head for w in matches[i]}
        # A predicate may explain a limit without repeating a single query term.
        if body <= original:
            result.protected.update(body)
        if not terms or head not in picked or len(body) > _SHORT:
            continue
        rows = body | (set(range(first, head)) & picked)
        result.neighbors.append((head, rows))
        if body <= picked:
            if _routine_name(routine) in names:
                result.anchors.update(rows)
            if len(terms) > strength:
                strength, best = len(terms), rows
    if not result.anchors:
        result.anchors.update(best)
    return result


def _compact(
    roots: dict[str, Node | None],
    lines: dict[str, list[str]],
    matches: dict[str, list[set[str]]],
    question: str,
    sizes: dict[str, list[int]],
    links: _Links,
    named_calls: set[tuple[str, int]],
    original: dict[str, set[int]],
) -> dict[str, set[int]]:
    """Try a shorter read anchored in query words. Use calls to connect the matches."""
    plain = {
        p: [{w for w in row if not w.startswith("call:")} for row in rows]
        for p, rows in matches.items()
    }
    if not all(any(rows) for rows in plain.values()):
        return original
    picked = _select(roots, lines, plain, question, sizes, links)
    if not picked:
        return original
    names = _spellings(question)
    bodies = {
        p: _bodies(p, roots[p], src, plain[p], picked[p], original[p], names)
        for p, src in lines.items()
    }
    if any(not b.anchors for b in bodies.values()):
        return original

    # A called helper can explain the result. In a caller, keep just the
    # selected window around the call. Do not follow another hop from either.
    near = {v for p, b in bodies.items() for i in b.anchors for v in links.get((p, i), ())}
    chosen = {p: b.anchors.copy() for p, b in bodies.items()}
    for p, b in bodies.items():
        for head, rows in b.neighbors:
            if (p, head) in near:
                chosen[p].update(rows)
            elif any((p, i) in near for i in rows & picked[p]):
                chosen[p].update(rows & picked[p])
    if sum(map(len, chosen.values())) > _LINES:
        return original
    # Preserve possible callees even for ambiguous names and frequent calls
    # excluded from ranking. A mention can prevent shortening, never prove a call.
    visible = names | {
        s for p, rows in chosen.items() for i in rows for s in _spellings(lines[p][i])
    }
    explicit = _references(question, {p.rsplit("/", 1)[-1] for p in lines})
    for p, rows in chosen.items():
        if not bodies[p].protected <= rows or not any(
            q != p and j in chosen[q] for i in rows for q, j in links.get((p, i), ())
        ):
            return original
        dropped = original[p] - rows
        if any((p, i) in named_calls for i in dropped):
            return original
        # A comment, string or different use cannot replace an explicit reference.
        if explicit and any(explicit & _spellings(lines[p][i]) for i in dropped):
            return original
        if _drops_routine(roots[p], visible, dropped, original[p]):
            return original

    def cost(plan: dict[str, set[int]]) -> int:
        return sum(_size(p, rows, sizes[p]) for p, rows in plan.items())

    def covered(plan: dict[str, set[int]]) -> set[str]:
        return {term for p, rows in plan.items() for i in rows for term in plain[p][i]}

    if cost(chosen) >= cost(original) or not covered(original) <= covered(chosen):
        return original
    return chosen


def _plan(
    roots: dict[str, Node | None],
    lines: dict[str, list[str]],
    matches: dict[str, list[set[str]]],
    question: str,
) -> tuple[ReadingRange, ...]:
    sizes = {
        p: [len(s.encode()) + len(str(i + 1)) + 2 for i, s in enumerate(src)]
        for p, src in lines.items()
    }
    links, named_calls = _related(roots, matches, question) if len(roots) > 1 else ({}, set())
    chosen = _select(roots, lines, matches, question, sizes)
    if (
        chosen
        and links
        # A token in another file cannot replace a verified group of substitutions.
        and not _placeholders(question)
        and all(roots.values())
        and len({p.rpartition(".")[2] for p in lines}) == 1
        and any(p != q for (p, _), edges in links.items() for q, _ in edges)
    ):
        chosen = _compact(roots, lines, matches, question, sizes, links, named_calls, chosen)
    return tuple(r for p, numbers in chosen.items() for r in _ranges(p, numbers))


def reading_ranges(question: str, sources: Mapping[str, str]) -> tuple[ReadingRange, ...]:
    """Suggest lines in up to three files the caller has already chosen and read.

    Use authorized text from one revision. This pure calculation opens no path and
    checks no revision. Keep gaps visible when presenting separate source ranges.
    An empty result leaves the read to the caller.
    """
    if (
        type(question) is not str
        or not 1 <= len(question) <= 256
        or not question.isprintable()
        or not isinstance(sources, Mapping)
        or not 1 <= len(sources) <= 3
    ):
        return ()
    names = _placeholders(question)
    terms = _query_words(question, names)
    if not terms and not names:
        return ()
    rows: dict[str, list[str]] = {}
    trees: dict[str, Node | None] = {}
    for path, text in sources.items():
        if (
            type(path) is not str
            or len(path) > 512
            or not repository_path(path)
            or type(text) is not str
            or not 0 < len(text) <= _FILE_BYTES
            or "\0" in text
            or not text.strip()
        ):
            return ()
        try:
            if len(text.encode()) > _FILE_BYTES or text.count("\n") > 16000:
                return ()
        except UnicodeEncodeError:
            return ()
        rows[path] = text.removesuffix("\n").split("\n")
        trees[path] = _root(path, text.encode())
    matches = {p: [_words(line) & terms for line in lines] for p, lines in rows.items()}
    return _plan(trees, rows, matches, question)
