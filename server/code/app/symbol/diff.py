"""Unified-diff parsing for the diff-shaped ops (code.impact, code.test_gate): the changed
lines on the side the index holds, the new-side ranges and the hunk context names, and the
touched definitions those lines sit in.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from typing import Any, Literal, NamedTuple

from server.code.domain.extract.treesitter import lang_for_path
from server.code.domain.index import coverage_runs as cr
from server.code.domain.index.test_gate import is_test_path
from server.code.domain.index.verdicts import is_graphed_path

# What a diff's changed lines are matched against. A class is a definition a diff can edit
# outside every method (an attribute, a decorator), and a line of its body is not the
# method's below it.
DEFINITION_KINDS = ("function", "method", "fixture", "class")
# Where a line `unmapped_lines` names sits: an old line the diff removes or replaces, the
# old line a run of added lines that replaces nothing follows, or a new line it adds
Side = Literal["removed", "inserted", "added"]


class Insertion(NamedTuple):
    """A run of added lines that replaces nothing. The two flags are read from the added
    text, so a hunk sent without its lines leaves both False."""

    # The old line the run follows (0 at the top of the file).
    after: int
    # Every added line is a decorator or annotation (`@name`): the run decorates the
    # definition that starts on the next line. A new function added there has other lines.
    decorates: bool = False
    # The first added line is indented at least as deep as the old line above it: where
    # indentation is the block structure, the run continues the block that line closes.
    continues: bool = False


class Block(NamedTuple):
    """A run of changed lines between two context lines, as the hunk shows them: the old
    lines `after + 1` on that it removes, and the lines it adds from new line `new` on."""

    after: int
    new: int
    removed: tuple[str, ...]
    added: tuple[str, ...]


class Hunk(NamedTuple):
    """What one hunk changes on the old side, the revision the index holds: a diff of a
    working tree starts from HEAD, a pull request's from its merge base."""

    # The function git named in the hunk header, '' when it named none.
    name: str
    # Old-side line ranges the hunk deletes or replaces, inclusive.
    removed: tuple[tuple[int, int], ...]
    # The runs of added lines that replace nothing.
    inserted: tuple[Insertion, ...]
    # Its runs of changed lines with their text; none for a hunk sent without its lines.
    blocks: tuple[Block, ...] = ()


def _hunk_context_name(ctx: str) -> str:
    """Function name from a hunk header's context (`@@ … @@ void
    BaseSettings<TTraits>::write(WriteBuffer & out)` → `BaseSettings::write`).
    Empty for non-function context (`public:`, a comment, a bare `try`). The coding-agent
    hooks compute this name, or none where the context is value-like or credential-shaped,
    before sending a diff (`hunkFunctionName` in
    integrations/claude-code-plugin/lib/loom-client.mjs; tests/unit/test_hook_diff_headers.py
    holds the two together)."""
    ctx = ctx.strip()
    if not ctx or "(" not in ctx:
        return ""
    head: str = ctx.split("(", 1)[0].strip()
    # drop template arguments (two passes for one level of nesting), keep scope operators
    head = re.sub(r"<[^<>]*>", "", head)
    head = re.sub(r"<[^<>]*>", "", head)
    tokens = head.split()
    if not tokens:
        return ""
    cand: str = tokens[-1].strip("&*")
    if cand in {"if", "for", "while", "switch", "return", "catch", "sizeof", "decltype"}:
        return ""
    if not re.fullmatch(r"~?[A-Za-z_]\w*(::~?[A-Za-z_]\w*)*", cand):
        return ""
    return cand


_HUNK_RE = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
# The line ends `str.splitlines` reads besides a newline: a hunk header's context ends at
# the first, as the hooks' `diffHeaders` cuts it
_CONTEXT_END_RE = re.compile("[\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def _parse_unified_diff_full(
    diff: str,
) -> tuple[dict[str, list[tuple[int, int]]], dict[str, set[str]], dict[str, list[Hunk]]]:
    """(ranges, header_names, changes): per path, the NEW-side line ranges, the function
    names git put in the hunk headers (`@@ … @@ <context>`), and each hunk's OLD-side
    changed lines. A hunk sent without its lines (the coding-agent hooks send headers
    only, from a zero-context diff) changes what its header's old range says: `-12,3`
    replaces lines 12 to 14, `-12,0` inserts after line 12. With context lines in a
    headers-only diff the range includes them."""
    ranges: dict[str, list[tuple[int, int]]] = {}
    names: dict[str, set[str]] = {}
    changes: dict[str, list[Hunk]] = {}
    # Split on newlines alone: `splitlines` also splits a form feed or another separator
    # inside a line, and the hunk's counts no longer match its lines. The newline that
    # ends the last line opens no line of its own.
    lines = [x.removesuffix("\r") for x in diff.removesuffix("\n").split("\n")]
    path = ""
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if line.startswith("+++ "):
            p = line[4:].strip()
            if p.startswith("b/"):
                p = p[2:]
            path = "" if p == "/dev/null" else p
            if path:
                ranges.setdefault(path, [])
                names.setdefault(path, set())
                changes.setdefault(path, [])
            continue
        m = _HUNK_RE.match(line) if path and line.startswith("@@") else None
        if not m:
            continue
        old_start, old_count = int(m.group(1)), int(m.group(2) or 1)
        start, count = int(m.group(3)), int(m.group(4) or 1)
        ranges[path].append((start, max(start, start + count - 1)))
        nm = _hunk_context_name(_CONTEXT_END_RE.split(m.group(5) or "", maxsplit=1)[0])
        if nm:
            names[path].add(nm)
        removed, inserted, blocks, i = _hunk_body(lines, i, (old_start, start), old_count, count)
        if not removed and not inserted:
            if old_count:
                removed = [(old_start, old_start + old_count - 1)]
            else:
                inserted = [Insertion(old_start)]
        changes[path].append(Hunk(nm, tuple(removed), tuple(inserted), blocks))
    return ranges, names, changes


def _file_header_at(lines: list[str], i: int, *, body_seen: bool) -> bool:
    """Whether `lines[i]` opens the next file's header where a hunk's counts still expect
    lines: the hunk came without its lines, or with fewer than its header counts. A
    `--- ` and `+++ ` pair inside a body is a removed and an added line unless a hunk
    header (or the end of the diff) follows it."""
    line = lines[i]
    after = lines[i + 1 : i + 3] + ["@@", "@@"]  # the end of the diff reads as a header
    if line.startswith("+++ "):
        return not body_seen or after[0].startswith("@@")
    if line.startswith("--- ") and after[0].startswith("+++ "):
        return not body_seen or after[1].startswith("@@")
    return False


_DECORATOR_RE = re.compile(r"\s*@\w")


def _indent(text: str) -> int:
    text = text.expandtabs()
    return len(text) - len(text.lstrip())


def _insertion(after: int, added: list[str], above: str | None) -> Insertion:
    """The insertion of `added` after old line `after`, whose text is `above` when the
    hunk showed it."""
    lines = [a for a in added if a.strip()]
    if not lines:
        return Insertion(after)
    return Insertion(
        after,
        decorates=all(_DECORATOR_RE.match(a) for a in lines),
        continues=bool(above and above.strip()) and _indent(lines[0]) >= _indent(above or ""),
    )


def _hunk_body(
    lines: list[str], i: int, starts: tuple[int, int], old_left: int, new_left: int
) -> tuple[list[tuple[int, int]], list[Insertion], tuple[Block, ...], int]:
    """(removed, inserted, blocks, next index): the old-side changes of the hunk body
    starting at `lines[i]`, whose header's ranges start at `starts` (old, new), read for as
    long as the header's line counts last, and its runs of changed lines. A run of added
    lines that follows removed lines replaces them and is no insertion of its own."""
    removed: list[tuple[int, int]] = []
    runs: list[tuple[int, list[str], str | None]] = []  # (after, added lines, the line above)
    blocks: list[tuple[int, int, list[str], list[str]]] = []  # Block's fields, in lists
    # A zero-count range names the line the hunk follows, any other its first line.
    old = starts[0] if old_left else starts[0] + 1
    new = starts[1] if new_left else starts[1] + 1
    in_run = False  # inside a run of changed lines that already removed or inserted
    seen = False
    above: str | None = None  # the old line before the next one, when the hunk showed it
    adding: list[str] | None = None  # the added lines of an insertion still being read
    while i < len(lines) and (old_left > 0 or new_left > 0):
        line = lines[i]
        if line.startswith("\\"):  # "\ No newline at end of file"
            i += 1
            continue
        if _file_header_at(lines, i, body_seen=seen):
            break
        if line.startswith("-") and old_left > 0:
            if not in_run:
                blocks.append((old - 1, new, [], []))
            if in_run and removed and removed[-1][1] == old - 1:
                removed[-1] = (removed[-1][0], old)
            else:
                removed.append((old, old))
            above, adding = line[1:], None
            blocks[-1][2].append(line[1:])
            old, old_left, in_run = old + 1, old_left - 1, True
        elif line.startswith("+") and new_left > 0:
            if not in_run:
                adding = []
                runs.append((old - 1, adding, above))
                blocks.append((old - 1, new, [], []))
            if adding is not None:
                adding.append(line[1:])
            blocks[-1][3].append(line[1:])
            new, new_left, in_run = new + 1, new_left - 1, True
        elif (line.startswith(" ") or not line) and old_left > 0 and new_left > 0:
            above, adding = line[1:], None
            old, old_left, new_left, in_run = old + 1, old_left - 1, new_left - 1, False
            new += 1
        else:
            break
        seen = True
        i += 1
    text = tuple(Block(a, n, tuple(r), tuple(d)) for a, n, r, d in blocks)
    return removed, [_insertion(*r) for r in runs], text, i


def _name_matches(qualified: str, header_name: str) -> bool:
    """`BaseSettings::write` matches `DB::BaseSettings::write`; a bare
    `maskPresignedURLParameters` matches its qualified form; never the
    reverse (a bare header name must not match every `x::write`)."""
    if not header_name:
        return False
    if qualified == header_name or qualified.endswith("::" + header_name):
        return True
    return False


def _bare(name: str) -> str:
    return name.rsplit("::", 1)[-1]


def _span(r: dict[str, Any]) -> tuple[int, int]:
    start = int(r["start_line"] or 0)
    return start, max(start, int(r["end_line"] or 0))


def _clip(ranges: list[cr.Range], within: list[cr.Range]) -> list[cr.Range]:
    """The parts of `ranges` inside `within`; both sorted and disjoint."""
    out: list[cr.Range] = []
    j = 0
    for a, b in ranges:
        while j < len(within) and within[j][1] < a:
            j += 1
        k = j
        while k < len(within) and within[k][0] <= b:
            out.append((max(a, within[k][0]), min(b, within[k][1])))
            k += 1
    return out


def _innermost(
    rows: list[dict[str, Any]], points: list[int], *, gap: bool = False
) -> dict[int, dict[str, Any]]:
    """The innermost row whose span holds each of `points` (sorted); with `gap`, the
    innermost that holds the point and the line after it. `rows` is ordered widest span
    first, so the innermost is written last."""
    owner: dict[int, dict[str, Any]] = {}
    for r in rows:
        start, end = _span(r)
        for n in points[bisect_left(points, start) : bisect_right(points, end - gap)]:
            owner[n] = r
    return owner


class _FileSpans:
    """The definition rows of one file, read for where a changed line sits."""

    def __init__(self, rows: list[dict[str, Any]], hunks: list[Hunk], *, indented: bool) -> None:
        # Widest span first: the innermost definition is the last one written.
        self.rows = sorted(rows, key=lambda r: _span(r)[0] - _span(r)[1])
        self.covered = cr.merge_ranges(_span(r) for r in self.rows)
        self.indented = indented
        self.starts = {_span(r)[0]: r for r in self.rows}
        self.ends = {_span(r)[1]: r for r in self.rows}
        gaps = sorted({ins.after for h in hunks for ins in h.inserted})
        self.holders = _innermost(self.rows, gaps, gap=True)
        # Rows by bare name in line order, with their start lines: a hunk header names a
        # definition, and the nearest one above the hunk is found by bisection.
        self.named: dict[str, tuple[list[int], list[dict[str, Any]]]] = {}
        for r in sorted(self.rows, key=lambda r: _span(r)[0]):
            starts, same = self.named.setdefault(_bare(str(r["qualified_name"])), ([], []))
            starts.append(_span(r)[0])
            same.append(r)

    def inserted_in(self, ins: Insertion) -> dict[str, Any] | None:
        """The definition an insertion edits. It sits between two old lines and is inside
        the innermost definition that holds both. The added text can say more: decorators
        edit the definition that starts below them, and in an indented language a run as
        deep as the line above continues the definition that line ends. Text added
        directly above a definition is otherwise a new one, which the index does not hold.
        A shallower run after a definition's last line is not placed: a row carries no
        column, so the run may be that definition's (a statement after its last nested
        block) or an outer one's (a method appended to a class that ends on the same
        line), and it counts as a changed line in no definition."""
        if ins.decorates and ins.after + 1 in self.starts:
            return self.starts[ins.after + 1]
        if self.indented and ins.continues and ins.after in self.ends:
            return self.ends[ins.after]
        return self.holders.get(ins.after)

    def holds(self, hunk: Hunk) -> bool:
        """Whether a changed line of the hunk sits in a definition."""
        for a, b in hunk.removed:
            i = bisect_left(self.covered, (a, 0))
            if (i < len(self.covered) and self.covered[i][0] <= b) or (
                i and self.covered[i - 1][1] >= a
            ):
                return True
        return any(self.inserted_in(ins) is not None for ins in hunk.inserted)

    def header_row(self, hunk: Hunk) -> dict[str, Any] | None:
        """The definition a hunk's header names, for a hunk whose lines sit in none: the
        nearest same-named row above the hunk, and only one the index holds no body extent
        for, where line numbers cannot tell."""
        first = min([a for a, _ in hunk.removed] + [ins.after for ins in hunk.inserted], default=0)
        starts, same = self.named.get(_bare(hunk.name), ([], []))
        for r in reversed(same[: bisect_right(starts, first)]):
            if _name_matches(str(r["qualified_name"]), hunk.name):
                return r if _span(r)[0] == _span(r)[1] else None
        return None

    def edited(self, hunks: list[Hunk]) -> tuple[list[dict[str, Any]], int]:
        """(the rows the hunks edit, their changed lines that sit in none). The edited
        definition is the innermost one whose span holds a changed line. The removed
        ranges are merged before the walk, so its cost follows the file's extent and not
        what the hunk headers claim."""
        removed = cr.merge_ranges(r for h in hunks for r in h.removed)
        inside = _clip(removed, self.covered)
        lines = [n for a, b in inside for n in range(a, b + 1)]
        out = {str(r["symbol_id"]): r for r in _innermost(self.rows, lines).values()}
        unmapped = cr.lines_in(removed) - len(lines)
        for ins in dict.fromkeys(ins for h in hunks for ins in h.inserted):
            row = self.inserted_in(ins)
            if row is None:
                unmapped += 1
            else:
                out[str(row["symbol_id"])] = row
        return list(out.values()), unmapped


def _touched_rows_for_diff(
    symbol_rows: list[dict[str, Any]],
    changes: dict[str, list[Hunk]],
) -> tuple[list[dict[str, Any]], list[str], int]:
    """(the touched definition rows in seed order, the ids the walk seeds, the changed
    lines that sit in no definition, counted in the files `symbol_rows` has a row of). A
    file with hunks touches the definitions its changed lines sit in; a file without hunks
    (files-only shape) touches every function in it. `symbol_rows` is one row per
    definition, as `functions_for_paths` returns them: it folds the two tiers' rows of a
    definition into one where their spans coincide, and that row carries every tier's id
    (`tier_ids`). Rows that share a name and sit apart are different definitions (a
    property's getter and setter, the arms of a conditional definition), and a changed line
    touches the one it sits in. Pure, so the diff shape's seed rule is testable without a
    repo."""
    by_path: dict[str, list[dict[str, Any]]] = {}
    for r in symbol_rows:
        by_path.setdefault(str(r["path"]), []).append(r)
    touched_rows: list[dict[str, Any]] = []
    unmapped = 0
    for p, rows in by_path.items():
        hunks = changes.get(p)
        if not hunks:
            touched_rows += [{**r, "via": "file"} for r in rows if str(r.get("kind")) != "class"]
            continue
        spans = _FileSpans(rows, hunks, indented=lang_for_path(p) == "python")
        by_lines: list[Hunk] = []
        for hunk in hunks:
            named = spans.header_row(hunk) if hunk.name and not spans.holds(hunk) else None
            if named is not None:
                touched_rows.append({**named, "via": "header"})
            else:
                by_lines.append(hunk)
        found, missed = spans.edited(by_lines)
        unmapped += missed
        touched_rows += [{**r, "via": "hunk"} for r in found]
    # One row per definition, named by a header or a line. The walk seeds every id it
    # carries: parser-tier edges point at the parser-tier id, and a definition seeded by
    # its compiler id alone would lose the callers only the parser saw.
    kept: dict[tuple[str, str], dict[str, Any]] = {}
    for r in touched_rows:
        ids = dict.fromkeys(map(str, r.get("tier_ids") or [r["symbol_id"]]))
        kept.setdefault((str(r["path"]), str(r["symbol_id"])), {**r, "tier_ids": list(ids)})
    # Deterministic, explainable order: the definitions a changed line sits in, then the
    # ones only a hunk header names, then whole-file seeds.
    rank = {"hunk": 0, "header": 1, "file": 2}
    out = sorted(
        kept.values(), key=lambda r: (rank[r["via"]], str(r["path"]), int(r["start_line"] or 0))
    )
    return out, list(dict.fromkeys(sid for r in out for sid in r["tier_ids"])), unmapped


def unmapped_changes(
    definitions: list[dict[str, Any]],
    changes: dict[str, list[Hunk]],
    *,
    added: dict[str, list[tuple[int, int]]] | None = None,
) -> bool:
    """Whether a changed line of a source file sits in no function the index holds
    (`unmapped_lines`): code.impact's `unmapped_changes`. The touched functions are then a
    floor. code.test_gate counts its own from `_touched_rows_for_diff`, where a line of a
    class body touches the class."""
    return bool(unmapped_lines(definitions, changes, added=added))


def unmapped_lines(
    definitions: list[dict[str, Any]],
    changes: dict[str, list[Hunk]],
    *,
    added: dict[str, list[tuple[int, int]]] | None = None,
) -> dict[str, list[tuple[int, int, Side]]]:
    """Per source file, the changed lines that sit in no function the index holds:
    outside every definition, in a class body, or in a file with no definition row. Each
    is a range `(first, last, side)`: old-side lines the diff removes or replaces
    (`removed`), the old line a run it inserts follows (`(after, after, "inserted")`), or
    new-side lines a block adds outside the definition whose first or last line it
    replaces (`added`, `_outside_definition`). A hunk its header credits to a definition
    the index holds no body extent for counts too: no line number says the definition
    holds it. A run or line an open PR adds whose new-side lines fall in the extent of a
    function its post-image adds (`added`, per path) is that function's. A test file's
    lines are not counted: its functions are leaves of the graph. Lines outside every
    definition are walked as ranges, and the definitions that hold the rest are found
    once per file, so the cost follows the file's extent and not what the hunk headers
    claim."""
    by_path: dict[str, list[dict[str, Any]]] = {}
    for r in definitions:
        by_path.setdefault(str(r["path"]), []).append(r)
    out: dict[str, list[tuple[int, int, Side]]] = {}
    for p, hunks in changes.items():
        if not hunks or not is_graphed_path(p) or is_test_path(p):
            continue
        indented = lang_for_path(p) == "python"
        spans = _FileSpans(by_path.get(p, []), hunks, indented=indented)
        missed: list[tuple[int, int, Side]] = []
        by_lines: list[Hunk] = []
        for hunk in hunks:
            named = spans.header_row(hunk) if hunk.name and not spans.holds(hunk) else None
            if named is None:
                by_lines.append(hunk)
                continue
            missed += [(a, b, "removed") for a, b in hunk.removed]
            missed += [(i.after, i.after, "inserted") for i in hunk.inserted]
        removed = cr.merge_ranges(r for h in by_lines for r in h.removed)
        inside = _clip(removed, spans.covered)
        missed += [(a, b, "removed") for a, b in _outside(removed, inside)]
        lines = [n for a, b in inside for n in range(a, b + 1)]
        owners = _innermost(spans.rows, lines)
        missed += [(n, n, "removed") for n in lines if str(owners[n].get("kind")) == "class"]
        extents = (added or {}).get(p) or []
        for hunk in by_lines:
            for ins in hunk.inserted:
                row = spans.inserted_in(ins)
                if row is None or str(row.get("kind")) == "class":
                    if not _in_added(hunk, ins, extents):
                        missed.append((ins.after, ins.after, "inserted"))
            for b in hunk.blocks:
                missed += [
                    (n, n, "added")
                    for n in _outside_definition(b, spans, indented=indented)
                    if not any(x <= n <= y for x, y in extents)
                ]
        if missed:
            out[p] = missed
    return out


def _outside_definition(b: Block, spans: _FileSpans, *, indented: bool) -> list[int]:
    """The new-side lines of block `b` outside the function whose first or last line it
    replaces, which the old line alone places in the function. At the first line, those
    above the added line that names it (`<bare name>(`); at the last, those below its
    closing line (`_closed_at`). A line that cannot be found leaves every added line on
    its side outside."""
    if not b.removed or not b.added:
        return []
    old = range(b.after + 1, b.after + len(b.removed) + 1)
    first = next((spans.starts[n] for n in old if n in spans.starts), None)
    last = next((spans.ends[n] for n in reversed(old) if n in spans.ends), None)
    out: set[int] = set()
    start = 0  # where the closing line is looked for from
    named = False  # `b.added[start]` names the function
    if first is not None and str(first.get("kind")) != "class":
        call = re.compile(
            r"(?<!\w)" + re.escape(_bare(str(first["qualified_name"])).lstrip("~")) + r"\s*\("
        )
        at = next((k for k, t in enumerate(b.added) if call.search(t)), len(b.added))
        out.update(range(at))
        if last is first:
            start, named = at, at < len(b.added)
    if last is not None and str(last.get("kind")) != "class" and start < len(b.added):
        end = b.removed[_span(last)[1] - b.after - 1]
        past = _closed_at(b.added, start, end, named=named, indented=indented)
        out.update(range(past, len(b.added)))
    return [b.new + k for k in sorted(out)]


def _closed_at(added: tuple[str, ...], start: int, end: str, *, named: bool, indented: bool) -> int:
    """The index in `added` of the first line past a function's closing line, looked for
    from `start`, `end` being the old text of the function's last line and `named` that
    `added[start]` names the function: in C++ and shell, past the first line that ends or
    starts with `}` at or left of `end`'s indent; in Python, the first non-blank line at
    or left of the definition's indent (named) or left of `end`'s. `start` when none is
    found."""
    if indented:
        ref = _indent(added[start]) + 1 if named else _indent(end)
        rest = range(start + named, len(added))
        return next((k for k in rest if added[k].strip() and _indent(added[k]) < ref), len(added))
    ref = _indent(end)
    for k in range(start, len(added)):
        t = added[k].strip()
        if (t.startswith("}") or t.endswith("}")) and _indent(added[k]) <= ref:
            return k + 1
    return start


def _in_added(hunk: Hunk, ins: Insertion, extents: list[tuple[int, int]]) -> bool:
    """Whether every new-side line of the run `ins` inserts lies in one of `extents`; a
    hunk sent without its lines says no."""
    for b in hunk.blocks:
        if b.after == ins.after and not b.removed and b.added:
            last = b.new + len(b.added) - 1
            return any(a <= b.new and last <= e for a, e in extents)
    return False


def _outside(ranges: list[cr.Range], inside: list[cr.Range]) -> list[cr.Range]:
    """The parts of `ranges` not in `inside`, the parts of them `_clip` kept."""
    out: list[cr.Range] = []
    j = 0
    for a, b in ranges:
        at = a
        while j < len(inside) and inside[j][0] <= b:
            if inside[j][0] > at:
                out.append((at, inside[j][0] - 1))
            at = max(at, inside[j][1] + 1)
            j += 1
        if at <= b:
            out.append((at, b))
    return out
