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
# old line a run of added lines with no text in the diff follows, or a new line it adds
Side = Literal["removed", "inserted", "added"]
# A diff's new side, per path: the extents of its functions there, `(start_line,
# end_line, seed)`, where `seed` is the id of the definition row a line the diff adds there
# is placed on, or a function's own when the index holds none (`paired_extents`), and ''
# for a function no row pairs with, whose lines are placed on none. A path it does not
# name has a new side nobody read.
NewSide = dict[str, list[tuple[int, int, str]]]


_ASCII_SPACE = " \t\f\v\r"


def is_blank(text: str) -> bool:
    """Whether a changed line is blank: spaces, tabs, form feeds, vertical tabs and a
    carriage return. A no-break space or another Unicode space is text."""
    return not text.strip(_ASCII_SPACE)


# A line inside a block comment reads `* ` and a doxygen command, or `* ` and prose: two
# words or more, the first with no comma, no operator spelled as a word, and an end no
# expression has. A continued expression (`* factor`, `* sizeof(T)`, `* a + b`,
# `* x, y);`, `* a and b`, `* \u03C0`, an identifier spelled by its character name) is code.
_COMMENT_BODY = re.compile(
    r"\* (?:[A-Za-z][\w']*\.?(?: +[A-Za-z][\w'-]*[.,:;!?]?)+|[@\\](?![uU][0-9A-Fa-f]|N\{)\w.*)"
)
# A line end that continues the line onto the next: a backslash, or the trigraph for one.
_CONTINUES = ("\\", "??/")
_OPERATOR_WORDS = frozenset(
    "and and_eq bitand bitor compl not not_eq or or_eq xor xor_eq sizeof alignof new delete "
    "const volatile".split()
)


def _comment_line(line: str) -> bool:
    """Whether a stripped C++ line is a comment that opens or closes nothing: a `//`
    comment that does not continue onto the next line (`_CONTINUES`), a `/* */` comment
    on its own, or a line inside one (`_COMMENT_BODY`). None holds a `*/` but its own, so
    taking it out or putting it in moves where no other comment ends, unless it sits
    inside a block comment the diff leaves as it was (a `/*` there is what `-Wcomment`
    reports)."""
    if line.startswith("//"):
        return "*/" not in line and not line.endswith(_CONTINUES)
    if line.startswith("/*"):
        return line.find("*/", 2) == len(line) - 2
    if "*/" in line or "/*" in line or line.endswith((";", ",")):
        return False
    if _COMMENT_BODY.fullmatch(line) is None:
        return False
    words = {w.strip(".,:;!?") for w in line[2:].split()}
    return line[2:3] in ("@", "\\") or not words & _OPERATOR_WORDS


def inert_lines(
    lines: dict[int, str],
    path: str,
    continued: frozenset[int] = frozenset(),
    unseen: frozenset[int] = frozenset(),
    opened: frozenset[int] = frozenset(),
) -> set[int]:
    """The lines of one side of `path` the diff changes (`lines`, by line) that change
    nothing a program does: blank lines (`is_blank`), and in C++ a comment line
    (`_comment_line`) or a whole block comment whose opening line, body and closing line
    the diff all changes on this side. A blank or comment line after a line that
    continues (`_CONTINUES`: a changed line above it, or the hunk's line above its run,
    `continued`) ends that line's macro or statement, so it is a change; so is a comment
    that starts a run the hunk shows no line above (`unseen`), or follows only blank
    lines of such a run, which may be such a line; so is a line holding `*/` in a run
    whose line above opens or continues a block comment (`opened`), since that `*/` ends
    the unchanged comment; and so is a blank Python line on line 1 or 2, which moves the
    lines an interpreter line and an encoding cookie are read on. A line of another
    language is inert only when blank: a Python `#` line may sit inside a module's
    string. The rule reads the changed lines and the line above each run alone: a
    comment-like C++ line inside a raw string literal reads as a comment, as a blank one
    does."""
    lang = lang_for_path(path)
    blank = {n for n, t in lines.items() if is_blank(t)}
    quiet = set()
    if lang == "cpp":
        quiet = {n for n, t in lines.items() if _comment_line(t.strip(_ASCII_SPACE))}
        for n, t in lines.items():
            opener = t.strip(_ASCII_SPACE)
            if not opener.startswith("/*") or "*/" in opener[2:]:
                continue
            body = []
            k = n + 1
            while k in lines and "*/" not in lines[k] and "/*" not in lines[k]:
                body.append(k)
                k += 1
            closer = lines.get(k, "").strip(_ASCII_SPACE)
            if closer.endswith("*/") and "*/" not in closer[:-2] and "/*" not in closer:
                quiet |= {n, *body, k}
    shielded = set(unseen)
    for n in unseen:
        k = n
        while k in blank and k + 1 in lines:
            k += 1
            shielded.add(k)
    for n in opened:
        k = n
        while k in lines:
            if "*/" in lines[k]:
                quiet.discard(k)
            k += 1
    quiet = {n for n in quiet - blank if n not in shielded} | blank
    if lang == "python":
        quiet -= {1, 2}  # the lines an interpreter line and an encoding cookie are read on
    return {
        n
        for n in quiet
        if n not in continued and not lines.get(n - 1, "").rstrip().endswith(_CONTINUES)
    }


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
    # The context line above the run, None when the hunk did not show one.
    above: str | None = None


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
    # Its header's new-side range: the first line and how many lines it holds.
    new: tuple[int, int] = (0, 0)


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
        changes[path].append(Hunk(nm, tuple(removed), tuple(inserted), blocks, (start, count)))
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
    blocks: list[tuple[int, int, list[str], list[str], str | None]] = []  # Block's fields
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
                blocks.append((old - 1, new, [], [], above))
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
                blocks.append((old - 1, new, [], [], above))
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
    text = tuple(Block(a, n, tuple(r), tuple(d), up) for a, n, r, d, up in blocks)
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


def paired_extents(
    functions: list[tuple[int, int, str, str]],
    parser_rows: list[dict[str, Any]],
    definitions: list[dict[str, Any]],
) -> list[tuple[int, int, str]]:
    """One file's new side (`NewSide`) from its functions there, `(start_line, end_line,
    qualified_name, own seed)`. A function with a seed of its own (one an open PR adds,
    which the walk seeds) places its lines on itself. Any other pairs by qualified name
    with the index's parser-tier rows of the file (`parser_rows`), which the same parser
    named, and places its lines on the definition row that carries the paired row's id
    (`definitions`, one row per definition with every tier's id in `tier_ids`). A name the
    file holds as often on both sides pairs in line order. A name held a different number
    of times (an overload added or deleted), or one the index does not hold in the file,
    pairs none of its functions: their seed is '', and their lines are placed on no
    definition."""
    row_of = {
        sid: str(d["symbol_id"])
        for d in definitions
        if str(d.get("kind")) != "class"
        for sid in map(str, d.get("tier_ids") or [d["symbol_id"]])
    }
    old: dict[str, list[dict[str, Any]]] = {}
    for r in sorted(parser_rows, key=lambda r: _span(r)[0]):
        if str(r.get("kind")) != "class":
            old.setdefault(str(r["qualified_name"]), []).append(r)
    new: dict[str, list[tuple[int, int]]] = {}
    out: list[tuple[int, int, str]] = []
    for a, b, name, own in sorted(functions):
        if own:
            out.append((a, b, own))
        else:
            new.setdefault(name, []).append((a, b))
    for name, spans in new.items():
        rows = old.get(name, [])
        if len(rows) != len(spans):
            out += [(a, b, "") for a, b in spans]
            continue
        out += [
            (a, b, row_of.get(str(r["symbol_id"]), ""))
            for (a, b), r in zip(spans, rows, strict=True)
        ]
    return out


def _decorated_start(start: int, changed: dict[int, str]) -> int:
    """The first line of a Python definition whose `def` or `class` is line `start` on
    one side of a diff: the parser's extent starts there, and the decorators the diff
    changes directly above it (`changed`, that side's changed lines by number) are its
    lines too."""
    while start - 1 in changed and _DECORATOR_RE.match(changed[start - 1]):
        start -= 1
    return start


def _widest_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`rows` as `_innermost` reads them: the innermost is written last."""
    return sorted(rows, key=lambda r: _span(r)[0] - _span(r)[1])


class _Placed:
    """One file's function extents on a diff's new side (`NewSide`), read for the
    definition row a line the diff adds is placed on. A Python function holds the
    decorators the diff adds above it (`_decorated_start`), as `_FileSpans` holds the
    ones it removes."""

    def __init__(
        self, extents: list[tuple[int, int, str]], hunks: list[Hunk], *, python: bool
    ) -> None:
        added = dict(_added_lines(hunks)) if python else {}
        self.rows = _widest_first(
            [
                {"start_line": _decorated_start(a, added), "end_line": b, "seed": s}
                for a, b, s in extents
            ]
        )

    def seeds(self, points: list[int]) -> dict[int, str]:
        """The seed of the innermost function that holds each of `points` (sorted): a
        definition row's id, a function's own, or '' for a function no row pairs with. A
        point no function holds is absent."""
        return {n: str(r["seed"]) for n, r in _innermost(self.rows, points).items()}


def _added_lines(hunks: list[Hunk]) -> list[tuple[int, str]]:
    """(new line, text) of every line the hunks add, in line order."""
    return [(b.new + k, t) for h in hunks for b in h.blocks for k, t in enumerate(b.added)]


def _removed_lines(hunks: list[Hunk]) -> dict[int, str]:
    """The text of every old line the hunks remove, by line."""
    return {b.after + 1 + k: t for h in hunks for b in h.blocks for k, t in enumerate(b.removed)}


class _FileSpans:
    """The definition rows of one file, read for where a changed line sits. A line holds
    the extents of the old side: a Python definition's holds the decorators the diff
    removes above it (`_decorated_start`), as `_Placed` holds the ones it adds."""

    def __init__(self, rows: list[dict[str, Any]], hunks: list[Hunk], *, indented: bool) -> None:
        self.rows = _widest_first(rows)
        removed = _removed_lines(hunks) if indented else {}
        # Each row's extent on the old side, with the row: `owners` reads them
        self.extents = _widest_first(
            [
                {
                    "start_line": _decorated_start(_span(r)[0], removed),
                    "end_line": _span(r)[1],
                    "row": r,
                }
                for r in rows
            ]
        )
        self.covered = cr.merge_ranges(_span(e) for e in self.extents)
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

    def owners(self, lines: list[int]) -> dict[int, dict[str, Any]]:
        """The innermost row whose old-side extent holds each of `lines` (sorted)."""
        return {n: e["row"] for n, e in _innermost(self.extents, lines).items()}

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

    def edited(
        self, hunks: list[Hunk], placed: _Placed | None = None
    ) -> tuple[list[dict[str, Any]], int]:
        """(the rows the hunks edit, the changed lines the old side places in none, which
        code.test_gate counts; `unmapped_lines` places each side's lines). The edited
        definition is the innermost one whose span holds a changed line. The removed
        ranges are merged before the walk, so its cost follows the file's extent and not
        what the hunk headers claim. With the file's new side read (`placed`), a line a
        hunk adds edits the definition row the function that holds it there pairs with,
        and a line of a function the index holds none of edits nothing. Without it, and
        for a hunk sent without its lines, a run it adds edits the definition
        `inserted_in` reads off the old side. A run with a line the new side places on no
        row (a member, a decorator or a method added in a class body) still edits the
        class `inserted_in` names (`_classes_of`), as code.test_gate reads it. With
        `placed`, the count holds only the removed lines in no definition and the runs of
        hunks sent without their lines, and nothing reads it."""
        removed = cr.merge_ranges(r for h in hunks for r in h.removed)
        inside = _clip(removed, self.covered)
        lines = [n for a, b in inside for n in range(a, b + 1)]
        out = {str(r["symbol_id"]): r for r in self.owners(lines).values()}
        unmapped = cr.lines_in(removed) - len(lines)
        guessed = [h for h in hunks if placed is None or not h.blocks]
        for ins in dict.fromkeys(ins for h in guessed for ins in h.inserted):
            row = self.inserted_in(ins)
            if row is None:
                unmapped += 1
            else:
                out[str(row["symbol_id"])] = row
        if placed is not None:
            added = [n for n, _ in _added_lines(hunks)]
            seeds = placed.seeds(added)
            by_id = {str(r["symbol_id"]): r for r in self.rows}
            unplaced: set[int] = set()
            for n in added:
                row = by_id.get(seeds.get(n, ""))
                if row is None:
                    unplaced.add(n)
                else:
                    out[str(row["symbol_id"])] = row
            out.update((str(r["symbol_id"]), r) for r in self._classes_of(hunks, unplaced))
        return list(out.values()), unmapped

    def _classes_of(self, hunks: list[Hunk], unplaced: set[int]) -> list[dict[str, Any]]:
        """The class rows `inserted_in` names for the runs the hunks insert that hold a
        line of `unplaced` (new lines no definition row of the new side holds)."""
        out: list[dict[str, Any]] = []
        for h in hunks:
            runs = {b.after: b for b in h.blocks if not b.removed}
            for ins in h.inserted:
                b = runs.get(ins.after)
                if b is None or unplaced.isdisjoint(range(b.new, b.new + len(b.added))):
                    continue
                row = self.inserted_in(ins)
                if row is not None and str(row.get("kind")) == "class":
                    out.append(row)
        return out


def _touched_rows_for_diff(
    symbol_rows: list[dict[str, Any]],
    changes: dict[str, list[Hunk]],
    *,
    new_side: NewSide | None = None,
) -> tuple[list[dict[str, Any]], list[str], int]:
    """(the touched definition rows in seed order, the ids the walk seeds, the changed
    lines the old side places in no definition, counted in the files `symbol_rows` has a
    row of: code.test_gate's count, where `unmapped_lines` places each side's; in a file
    `new_side` holds, only the removed lines and the runs of hunks sent without their
    lines, which code.impact drops). A file with hunks touches the definitions its
    changed lines sit in, a line it adds on the diff's `new_side` where that was read
    (`_FileSpans.edited`); a file without hunks (files-only shape) touches every function
    in it. `symbol_rows` is one row per definition, as `functions_for_paths` returns
    them: it folds the two tiers' rows of a definition into one where their spans
    coincide, and that row carries every tier's id (`tier_ids`). Rows that share a name
    and sit apart are different definitions (a property's getter and setter, the arms of
    a conditional definition), and a changed line touches the one it sits in. Pure, so
    the diff shape's seed rule is testable without a repo."""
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
        placed = (
            _Placed(new_side[p], hunks, python=spans.indented)
            if new_side is not None and p in new_side
            else None
        )
        found, missed = spans.edited(by_lines, placed)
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


def unmapped_lines(
    definitions: list[dict[str, Any]],
    changes: dict[str, list[Hunk]],
    *,
    new_side: NewSide | None = None,
) -> dict[str, list[tuple[int, int, Side]]]:
    """Per source file, the changed lines that are not inert (`inert_lines`) and sit in no
    function, each placed on its own side: a line the diff removes or replaces against
    the definitions the index holds (`definitions`, the old side), a line it adds against
    the functions of `new_side`, where no definition row says anything. Each is a range
    `(first, last, side)`: old-side lines (`removed`), new-side lines (`added`), or the
    old line a run added by a hunk sent without its lines follows (`(after, after,
    "inserted")`), which no line places. Outside every definition, in a class body, in a
    file with no definition row, or added where the new side holds no function, where
    its innermost function pairs with no definition row, or where the new side was not
    read, a line is in none; a Python definition holds the decorators the diff removes
    or adds directly above it (`_decorated_start`). A line a hunk removes counts too when
    the hunk's header credits it to a definition the index holds no body extent for: no
    line number says the definition holds it. A hunk sent without its lines that replaces
    lines adds the lines of its header's new range, which nothing places. A line the diff
    carries no text of is never inert. Any of these makes code.impact's
    `unmapped_changes`, and its touched functions a floor; code.test_gate counts its own
    from `_touched_rows_for_diff`, where a line of a class body touches the class. A test
    file's lines are not counted: its functions are leaves of the graph. Lines outside
    every definition are walked as ranges, the definitions that hold the rest are found
    once per file and the lines the diff adds by bisection, so the cost follows the
    file's extent and the diff's lines, not what the hunk headers claim."""
    by_path: dict[str, list[dict[str, Any]]] = {}
    for r in definitions:
        by_path.setdefault(str(r["path"]), []).append(r)
    out: dict[str, list[tuple[int, int, Side]]] = {}
    for p, hunks in changes.items():
        if not hunks or not is_graphed_path(p) or is_test_path(p):
            continue
        spans = _FileSpans(by_path.get(p, []), hunks, indented=lang_for_path(p) == "python")
        seeds = (
            _Placed(new_side[p], hunks, python=spans.indented).seeds(
                [n for n, _ in _added_lines(hunks)]
            )
            if new_side is not None and p in new_side
            else None
        )
        text = _removed_lines(hunks)
        keys = sorted(text)
        inert_old = inert_lines(text, p, *_continued(hunks, removed=True))
        inert_new = inert_lines(dict(_added_lines(hunks)), p, *_continued(hunks, removed=False))
        missed: list[tuple[int, int, Side]] = []
        by_lines: list[Hunk] = []
        for hunk in hunks:
            named = spans.header_row(hunk) if hunk.name and not spans.holds(hunk) else None
            if named is None:
                by_lines.append(hunk)
                continue
            missed += _changed(list(hunk.removed), keys, inert_old)
            missed += _added(hunk, seeds, inert_new)
        removed = cr.merge_ranges(r for h in by_lines for r in h.removed)
        inside = _clip(removed, spans.covered)
        missed += _changed(_outside(removed, inside), keys, inert_old)
        lines = [n for a, b in inside for n in range(a, b + 1)]
        owners = spans.owners(lines)
        missed += [
            (n, n, "removed")
            for n in lines
            if str(owners[n].get("kind")) == "class" and n not in inert_old
        ]
        for hunk in by_lines:
            missed += _added(hunk, seeds, inert_new)
        if missed:
            out[p] = missed
    return out


def _continued(
    hunks: list[Hunk], *, removed: bool
) -> tuple[frozenset[int], frozenset[int], frozenset[int]]:
    """(continued, unseen, opened): the first line of each run of `hunks` on one side
    whose line above, as the hunk shows it, ends with `\\` or `??/` (`_CONTINUES`); of
    each run, other than one at the top of the file, the hunk shows no line above (a diff
    with no context); and of each run whose line above starts with `/*` or `*` and holds
    no `*/`, so may sit inside a block comment."""
    continued, unseen, opened = set(), set(), set()
    for b in (b for h in hunks for b in h.blocks):
        first = b.after + 1 if removed else b.new
        if not (b.removed if removed else b.added) or first <= 1:
            continue
        if b.above is None:
            unseen.add(first)
        elif b.above.rstrip().endswith(_CONTINUES):
            continued.add(first)
        above = (b.above or "").strip(_ASCII_SPACE)
        if above.startswith(("/*", "*")) and "*/" not in above:
            opened.add(first)
    return frozenset(continued), frozenset(unseen), frozenset(opened)


def _changed(
    ranges: list[cr.Range], keys: list[int], inert: set[int]
) -> list[tuple[int, int, Side]]:
    """The old-side lines of `ranges` that are not `inert`, as `removed` ranges: a range
    whose every line the diff carries (`keys`, in order) by its lines that are not inert,
    any other whole."""
    out: list[tuple[int, int, Side]] = []
    for a, b in ranges:
        held = keys[bisect_left(keys, a) : bisect_right(keys, b)]
        if len(held) < b - a + 1:
            out.append((a, b, "removed"))
            continue
        out += [(n, n, "removed") for n in held if n not in inert]
    return out


def _added(
    hunk: Hunk, seeds: dict[int, str] | None, inert: set[int]
) -> list[tuple[int, int, Side]]:
    """The lines `hunk` adds that are not `inert` and that no definition row of the new side
    holds (`seeds`, the seed of the innermost function that holds each; None when the new
    side was not read). For a hunk sent without its lines, the old line each run it adds
    follows, and the new range of one that replaces lines."""
    if not hunk.blocks:
        out: list[tuple[int, int, Side]] = [(i.after, i.after, "inserted") for i in hunk.inserted]
        first, count = hunk.new
        if hunk.removed and count:
            out.append((first, first + count - 1, "added"))
        return out
    return [
        (n, n, "added")
        for n, t in _added_lines([hunk])
        if n not in inert and not (seeds or {}).get(n)
    ]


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
