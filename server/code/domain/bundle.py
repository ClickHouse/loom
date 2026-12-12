"""A scope bundle (`code.read` with `prefix`): the indexed files under a directory as one
reply within a token budget. Whole when the scope fits; else each file's outline plus
the bodies of its most-called units. Estimates plan the bundle, and an exact pass over
the text the reply carries, measured as an MCP client receives it (`json.dumps`,
ASCII-escaped), holds it to the budget.

Pure: `server.code.app.read_bundle` reads the rows and the blobs and serializes."""

from __future__ import annotations

import bisect
import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from server.code.domain.units import (
    CHARS_PER_TOKEN,
    MCP_REPLY_MAX_CHARS,
    estimate_json_tokens,
    fill_budget,
    kind_of_path,
    reply_chars,
)

DEFAULT_BUDGET = 16_000
MCP_MAX = 20_000
HTTP_MAX = 64_000
MCP_FILL = 0.85
# 4.0 is the largest CHARS_PER_TOKEN rate, so a plan within this many estimated tokens is
# close to MCP_REPLY_MAX_CHARS characters and seldom needs a character demotion.
MCP_EFFECTIVE_MAX = MCP_REPLY_MAX_CHARS // 4
# not a setting: a bundle reads at most this many files; a larger scope answers with its
# per-directory counts, so the caller picks a child.
BUNDLE_MAX_FILES = 2_000
LEFT_OUT_MAX = 500
CHILDREN_MAX = 200
# not a setting: units whose callers a bundle counts, about ten caller reads.
FAN_IN_UNITS_MAX = 4_000
# Estimates only: JSON escaping (newlines, quotes, \uXXXX) adds about this much to source.
ESCAPE = 1.08
# A file block's JSON besides its path and text:
# {"path":…,"blob":<40>,"mode":"outline","tokens":99999,"text":…}
HEADER_CHARS = 120
# The notes a transport may add to the reply (namespace_resolved, a default namespace).
TRANSPORT_ALLOWANCE = 50
# The summary a count reserves room for when it says whether the scope fits whole; a
# bundle costs the longest summary it can write (`summary_bound`).
SUMMARY_PLAN_CHARS = 450
# The as_of block's reserve is its serialized length rounded up to this step.
AS_OF_STEP = 250
# What `kind_of_path` reads as the extension (`PurePosixPath.suffix`), as one RE2 pattern
# over the whole path: the last segment's text after its last dot, when that dot is
# neither the segment's first nor its last character.
EXT_RE = r"(?s)^(?:.*/)?[^/]+\.([^./]+)$"

Mode = Literal["full", "outline", "left_out"]
Reason = Literal["budget", "unreadable"]


def base_dir(prefix: str) -> str:
    """The directory children are counted under: `prefix` when it ends in `/`, else up
    to and including its last `/`, else the root ('')."""
    return prefix if prefix.endswith("/") else prefix[: prefix.rfind("/") + 1]


def child_of(base: str, path: str) -> str:
    """The child directory of `base` that holds `path` (`base` + one segment + `/`),
    or `base` for a file directly under it."""
    seg, slash, _ = path[len(base) :].partition("/")
    return f"{base}{seg}/" if slash else base


@dataclass(frozen=True)
class Budget:
    requested: int
    budget: int
    fill: float
    effective: int
    clamped: bool
    max_chars: int | None  # MCP_REPLY_MAX_CHARS over MCP, else None


def budget_for(token_budget: int | None, *, mcp: bool) -> Budget:
    """MCP caps the budget at MCP_MAX, fills 85 % of it and never more than
    MCP_EFFECTIVE_MAX; HTTP, the SDK and the primer take up to HTTP_MAX, filled whole."""
    requested = token_budget or DEFAULT_BUDGET
    if not mcp:
        budget = min(requested, HTTP_MAX)
        return Budget(requested, budget, 1.0, budget, False, None)
    budget = min(requested, MCP_MAX)
    effective = min(math.floor(budget * MCP_FILL), MCP_EFFECTIVE_MAX)
    clamped = effective < math.floor(requested * MCP_FILL)
    return Budget(requested, budget, MCP_FILL, effective, clamped, MCP_REPLY_MAX_CHARS)


def as_of_reserve(chars: int) -> int:
    """The characters a reply reserves for an as_of block of `chars` characters."""
    return max(1, math.ceil(chars / AS_OF_STEP)) * AS_OF_STEP


def rate(path: str) -> float:
    return CHARS_PER_TOKEN[kind_of_path(path)]


def escaped_len(text: str) -> int:
    """The length of `text` inside a JSON string as the MCP text block writes it,
    quotes excluded. Escaping is per character, so a concatenation's is the sum of its
    parts'."""
    return len(json.dumps(text)) - 2


def text_tokens(text: str, path: str) -> int:
    return math.ceil(len(json.dumps(text)) / rate(path))


def header_tokens(path: str) -> int:
    return (len(path) + HEADER_CHARS) // 4 + 1


def block_tokens(path: str, text: str) -> int:
    """What one file block of the reply costs: its text at the path's rate, plus its
    other fields."""
    return text_tokens(text, path) + header_tokens(path)


def file_cost_estimate(path: str, size_bytes: int) -> int:
    """A whole file's block, estimated from its size: what count mode sums per directory
    (`prefix_token_counts` computes the same in SQL) and what plans a bundle."""
    return math.ceil(size_bytes * ESCAPE / rate(path)) + header_tokens(path)


def reply_tokens(reply: dict[str, Any]) -> int:
    """The token estimate of a serialized `code.read` reply: everything but the bundle's
    files and left-out rows as compact JSON, the transport allowance, each file's
    `block_tokens`, and the left-out rows as compact JSON."""
    bundle = reply.get("bundle") or {}
    files, left = bundle.get("files") or [], bundle.get("left_out") or []
    skeleton = {**reply, "bundle": {**bundle, "files": [], "left_out": []}} if bundle else reply
    return (
        estimate_json_tokens(skeleton)
        + TRANSPORT_ALLOWANCE
        + sum(block_tokens(f["path"], f["text"]) for f in files)
        + estimate_json_tokens(left)
    )


@dataclass(frozen=True)
class Unit:
    """A body the bundle can carry: an outermost function, method or fixture."""

    path: str
    start_line: int
    end_line: int
    qualified_name: str
    ids: tuple[str, ...]  # every symbol id of the definition, both tiers
    fan_in: int = 0

    @property
    def key(self) -> str:
        """The definition its ids are counted for (`caller_counts`)."""
        return f"{self.path}:{self.start_line}"

    @property
    def header(self) -> str:
        return (
            f"--- body {self.start_line}-{self.end_line} {self.qualified_name} "
            f"(fan-in {self.fan_in})"
        )


@dataclass
class FilePlan:
    path: str
    blob: str
    size_bytes: int
    loc: int
    readable: bool  # indexed source the mirror holds: chunks, a blob id, not a fixture or notebook
    outline: list[str] = field(default_factory=list)  # `outline_line`s, source order
    units: list[Unit] = field(default_factory=list)
    score: int = 0  # the fan-in of its units
    mode: Mode = "left_out"
    bodies: list[Unit] = field(default_factory=list)
    text: str | None = None  # the blob, when read
    reason: Reason = "budget"


def outline_line(entry: dict[str, Any]) -> str:
    """`<start>-<end> <kind> <qualified_name><signature>` of an `outline_entry`."""
    sig = " ".join(str(entry.get("signature") or "").split())
    return (
        f"{entry['start_line']}-{entry['end_line']} {entry['kind']} {entry['qualified_name']}{sig}"
    )


def units_of(
    path: str,
    entries: Sequence[dict[str, Any]],
    raw: Iterable[dict[str, Any]],
    kinds: Sequence[str],
) -> list[Unit]:
    """The outermost `outline_entry` rows of `kinds` in one file (no other one holds
    their span, so a nested body is never paid twice), each with every raw row id of its
    qualified name that starts inside it: parser-tier edges point at the parser's id."""
    ids: dict[str, list[tuple[int, str]]] = {}
    for row in raw:
        ids.setdefault(str(row.get("qualified_name") or ""), []).append(
            (int(row.get("start_line") or 0), str(row.get("symbol_id") or ""))
        )
    units: list[Unit] = []
    reach = 0  # the last line the outermost unit so far covers
    for e in sorted(
        (e for e in entries if e["kind"] in kinds), key=lambda e: (e["start_line"], -e["end_line"])
    ):
        if e["end_line"] <= reach:
            continue
        reach = e["end_line"]
        qn, start, end = e["qualified_name"], e["start_line"], e["end_line"]
        own = dict.fromkeys(i for line, i in ids.get(qn, ()) if start <= line <= end and i)
        units.append(Unit(path, start, end, qn, tuple(own)))
    return units


def with_fan_in(files: Sequence[FilePlan], call_sites: dict[str, int]) -> None:
    """Each unit's fan-in from `call_sites` (`Unit.key` -> live call sites; a unit not
    counted keeps 0), and each file's score."""
    for f in files:
        f.units = [replace(u, fan_in=call_sites.get(u.key, 0)) for u in f.units]
        f.score = sum(u.fan_in for u in f.units)


def outline_text(outline: Sequence[str], bodies: Sequence[Unit], lines: Sequence[str]) -> str:
    """An outline block: the outline lines, then each body's `--- body` line and its
    source lines verbatim (`lines` is the file split on "\\n" only)."""
    parts = list(outline)
    for u in bodies:
        parts.append(u.header)
        parts.extend(lines[u.start_line - 1 : u.end_line])
    return "\n".join(parts)


def _parts_len(parts: Iterable[str]) -> int:
    """Σ escaped length of each part plus its "\\n" separator (one more than a block has)."""
    return sum(escaped_len(p) + 2 for p in parts)


def _outline_cost(f: FilePlan) -> int:
    return math.ceil(_parts_len(f.outline) / rate(f.path)) + header_tokens(f.path)


def body_cost_estimate(f: FilePlan, u: Unit) -> int:
    avg = f.size_bytes / max(f.loc, 1)
    chars = (u.end_line - u.start_line + 1) * avg * ESCAPE + len(u.header) + 2
    return math.ceil(chars / rate(f.path))


def ranked(files: Iterable[FilePlan]) -> list[FilePlan]:
    """Highest score first, then by path: the order outlines are kept and whole files read."""
    return sorted(files, key=lambda f: (-f.score, f.path))


def _by_fan_in(units: Iterable[Unit]) -> list[Unit]:
    return sorted(units, key=lambda u: (-u.fan_in, u.path, u.start_line))


def left_out_room(effective: int) -> int:
    return min(1_500, effective // 10)


def plan(files: Sequence[FilePlan], budget: Budget, reserve_env: int, whole_env: int) -> None:
    """Set each file's mode and bodies from estimates. Every readable file whole when
    they all fit (an unreadable one as its outline); else outlines by score, then bodies
    by fan-in, then a file whose whole text costs no more than its outline and bodies is
    promoted to whole. `reserve_env` is the reply besides its files and left-out rows with
    the `summary_bound`; `whole_env` the same with the summary of every file whole."""
    room = budget.effective - reserve_env
    outline_cost = {f.path: _outline_cost(f) for f in files if f.outline}
    for f in files:
        f.reason = "budget" if f.readable or f.outline else "unreadable"
    need = sum(
        file_cost_estimate(f.path, f.size_bytes) if f.readable else outline_cost.get(f.path, 0)
        for f in files
    )
    if need <= budget.effective - (whole_env if all(f.readable for f in files) else reserve_env):
        for f in files:
            f.mode = "full" if f.readable else "outline" if f.outline else "left_out"
        return
    room -= left_out_room(budget.effective)
    order = ranked(files)
    kept, _ = fill_budget(
        [f for f in order if f.outline], lambda f: outline_cost[f.path], max(room, 0)
    )
    for f in kept:
        f.mode = "outline"
        room -= outline_cost[f.path]
    by_path = {f.path: f for f in kept}
    cost = {u: body_cost_estimate(f, u) for f in kept if f.readable for u in f.units}
    taken, rest = fill_budget(_by_fan_in(cost), cost.__getitem__, max(room, 0))
    for u in taken:
        by_path[u.path].bodies.append(u)
        room -= cost[u]
    for f in kept:
        whole = file_cost_estimate(f.path, f.size_bytes)
        planned = outline_cost[f.path] + sum(cost[u] for u in f.bodies)
        if f.readable and whole <= planned:
            f.mode, f.bodies = "full", []
            room += planned - whole
    more, _ = fill_budget(
        [u for u in rest if by_path[u.path].mode == "outline"], cost.__getitem__, max(room, 0)
    )
    for u in more:
        by_path[u.path].bodies.append(u)
    for f in kept:
        f.bodies.sort(key=lambda u: u.start_line)


@dataclass(frozen=True)
class Scope:
    """What the summary says of the scope besides the plan's counts."""

    prefix: str
    files: int
    tokens: int  # every file whole, estimated
    expected_output: int  # reference fixtures under the prefix, counted, not included
    no_mirror: bool  # no source on this server: outlines only
    fan_in_units: tuple[int, int] = (0, 0)  # (counted, all) when not every unit was counted
    outline_capped: str = ""  # the first file whose outline rows were cut


def summary(
    scope: Scope,
    budget: Budget,
    *,
    full: int,
    outline: int,
    bodies: int,
    left: int,
    unread: int,
    first: str,
    child: str,
) -> str:
    """The bundle's first line: what it holds against the budget, what was left out
    and why, and the next call for what it does not carry. `first` is the first outlined
    or left-out file by path ('' when every file is whole); `child` the child directory
    with the most left-out tokens ('' when none sits below one)."""
    e = budget.effective
    held = (
        "every file in full"
        if not first
        else f"{full:,} full, {outline:,} outline with {bodies:,} bodies by fan-in"
    )
    text = (
        f"{scope.prefix or '(root)'}: {scope.files:,} files, est. {scope.tokens:,} tokens "
        f"{'within' if scope.tokens <= e else 'over'} {e:,}: {held}; {left:,} left out"
    )
    if scope.expected_output:
        text += f"; {scope.expected_output:,} expected-output files not included"
    if budget.clamped:
        text += f"; budget clamped to {e:,} over MCP"
    if scope.no_mirror:
        text += "; source unread on this server: outlines only"
    if unread:
        text += f"; {unread:,} files with unreadable source as outlines"
    if first:  # what qualifies the outlines and the next call; none when every file is whole
        if scope.fan_in_units[0]:
            counted, every = scope.fan_in_units
            text += f"; fan-in read for {counted:,} of {every:,} units"
        if scope.outline_capped:
            text += f"; outline rows capped for {scope.outline_capped}"
        text += f'; for a file\'s body call code.read path="{first}" with start_line and end_line'
        if child:
            text += (
                f', or read a child directory with prefix="{child}" (count_only=true sizes them)'
            )
    return text + "."


def summary_bound(scope: Scope, budget: Budget, files: Sequence[FilePlan]) -> str:
    """The longest summary `fit` can write for these files: every clause, each count at
    its largest, each path as long as the longest escaped path of the scope. Its cost
    bounds the real summary's in compact and in ASCII-escaped JSON alike."""
    n = len(files)
    widest = "x" * max(escaped_len(f.path) for f in files)
    return summary(
        scope,
        budget,
        full=n,
        outline=n,
        bodies=sum(len(f.units) for f in files),
        left=n,
        unread=n,
        first=widest,
        child=widest,
    )


def minimum_budget(budget: Budget, skeleton_tokens: int, skeleton_chars: int) -> int:
    """0 when the reply's own fields (`skeleton_*`, the summary at its bound) and the
    left-out rows' room fit the budget, else the smallest `token_budget` that gives them
    room."""
    room = left_out_room(budget.effective)
    chars_fit = budget.max_chars is None or skeleton_chars + 4 * room <= budget.max_chars
    if skeleton_tokens + room <= budget.effective and chars_fit:
        return 0
    effective = skeleton_tokens
    while effective < skeleton_tokens + left_out_room(effective):
        effective = skeleton_tokens + left_out_room(effective)
    return math.ceil(effective / budget.fill) + 1


@dataclass(frozen=True)
class Fitted:
    files: list[dict[str, Any]]  # BundleFile rows, path order
    left_out: list[dict[str, Any]]  # BundleLeftOut rows, path order, fitted to their room
    left_out_count: int
    total: int  # the reply's tokens, at most budget.effective
    summary: str


@dataclass
class _Block:
    """One file's block in the exact pass: escaped lengths, computed once."""

    f: FilePlan
    rate: float
    head_tokens: int
    head_chars: int  # its JSON besides the text, ", " included
    outline_len: int  # _parts_len of the outline lines
    lines: list[str] = field(default_factory=list)
    body_len: dict[Unit, int] = field(default_factory=dict)  # header and lines, separators included
    whole_len: int = 0  # the text's escaped length
    text_len: int = 0  # the block's escaped length as it stands

    def measure(self) -> None:
        if self.f.mode == "full":
            self.text_len = self.whole_len
        else:
            self.text_len = self.outline_len + sum(self.body_len[u] for u in self.f.bodies) - 2

    @property
    def tokens(self) -> int:
        return math.ceil((self.text_len + 2) / self.rate) + self.head_tokens

    @property
    def chars(self) -> int:
        return self.text_len + 2 + self.head_chars


def _block(f: FilePlan, budget: Budget) -> _Block:
    head = {"path": f.path, "blob": f.blob, "mode": "outline", "tokens": budget.effective}
    b = _Block(
        f,
        rate(f.path),
        header_tokens(f.path),
        reply_chars({**head, "text": ""}),  # the "" stands in for ", " before the next block
        _parts_len(f.outline),
    )
    if f.text is not None:
        b.lines = f.text.split("\n")
        sums = [0]
        for line in b.lines:
            sums.append(sums[-1] + escaped_len(line) + 2)
        b.whole_len = sums[-1] - 2
        for u in f.units:
            last = min(u.end_line, len(b.lines))
            if u.start_line <= last:
                b.body_len[u] = escaped_len(u.header) + 2 + sums[last] - sums[u.start_line - 1]
        f.bodies = [u for u in f.bodies if u in b.body_len]  # past the blob's last line
    b.measure()
    return b


class _LeftOut:
    """The left-out list, sorted by path, and the prefix of it the reply carries."""

    def __init__(self, room: int, max_chars: int | None) -> None:
        self.room, self.max_chars = room, max_chars
        self.paths: list[str] = []
        self.rows: dict[str, tuple[dict[str, Any], int, int]] = {}  # path -> row, compact, ascii
        self.tokens = self.chars = self.shown = 0

    def add(self, files: Iterable[FilePlan]) -> None:
        for f in files:
            row = {
                "path": f.path,
                "tokens": file_cost_estimate(f.path, f.size_bytes),
                "reason": f.reason,
            }
            compact = len(json.dumps(row, separators=(",", ":"), ensure_ascii=False))
            self.rows[f.path] = (row, compact, reply_chars(row))
            bisect.insort(self.paths, f.path)
        self._fit()

    def _fit(self) -> None:
        compact = chars = 2
        self.shown = self.tokens = self.chars = 0
        for path in self.paths[:LEFT_OUT_MAX]:
            _, c, a = self.rows[path]
            if (compact + c + 1) // 4 > self.room or (
                self.max_chars is not None and chars + a + 2 > 4 * self.room
            ):
                break
            compact += c + (1 if self.shown else 0)
            chars += a + (2 if self.shown else 0)
            self.shown += 1
            self.tokens, self.chars = compact // 4, chars

    def shown_rows(self) -> list[dict[str, Any]]:
        return [self.rows[p][0] for p in self.paths[: self.shown]]


def fit(
    files: Sequence[FilePlan],
    budget: Budget,
    scope: Scope,
    skeleton: tuple[int, int],
    whole: tuple[int, int],
) -> Fitted:
    """The exact pass over a plan whose sources are read: a file whose text did not
    arrive is an outline; then the weakest body, else the lowest-score whole file
    (made an outline), else the last outline (left out) goes until the reply fits its
    tokens and, over MCP, its characters; then the bodies that still fit are added at
    their exact cost. `skeleton` is the (tokens, characters) of the reply without its
    files and left-out rows, with the `summary_bound`, as_of and transport allowance;
    `minimum_budget` has checked that it leaves room. `whole` is the same with the exact
    summary of every file whole, which costs the reply while no file is demoted."""
    unread = _drop_unread(files, scope)
    left = _LeftOut(left_out_room(budget.effective), budget.max_chars)
    left.add(f for f in files if f.mode == "left_out")
    reply = _Reply(
        budget,
        {f.path: _block(f, budget) for f in files if f.mode != "left_out"},
        left,
        whole if all(f.mode == "full" for f in files) else skeleton,
    )
    reply.demote(skeleton)
    reply.top_up()
    return reply.render(scope, unread)


def _drop_unread(files: Sequence[FilePlan], scope: Scope) -> int:
    """A file the plan carries whole or with bodies whose text did not arrive keeps its
    outline only (left out as unreadable without one); how many, unless no mirror."""
    unread = 0
    for f in files:
        if f.text is None and (f.mode == "full" or f.bodies):
            unread += not scope.no_mirror
            f.bodies = []
            if f.mode == "full" and not f.outline:
                f.mode, f.reason = "left_out", "unreadable"
            elif f.mode == "full":
                f.mode = "outline"
    return unread


@dataclass
class _Reply:
    """The reply's blocks and left-out rows in the exact pass, with its running cost:
    `base` (a skeleton) plus every block and the left-out rows shown."""

    budget: Budget
    blocks: dict[str, _Block]
    left: _LeftOut
    base: tuple[int, int]
    tokens: int = 0
    chars: int = 0

    def __post_init__(self) -> None:
        blocks = self.blocks.values()
        self.tokens = self.base[0] + sum(b.tokens for b in blocks) + self.left.tokens
        self.chars = self.base[1] + sum(b.chars for b in blocks) + self.left.chars

    def over(self, tokens: int = 0, chars: int = 0) -> bool:
        max_chars = self.budget.max_chars
        return self.tokens + tokens > self.budget.effective or (
            max_chars is not None and self.chars + chars > max_chars
        )

    def demote(self, skeleton: tuple[int, int]) -> None:
        blocks = self.blocks.values()
        bodies = _by_fan_in(u for b in blocks for u in b.f.bodies)
        whole = ranked(b.f for b in blocks if b.f.mode == "full")
        outlines = ranked(b.f for b in blocks if b.f.mode == "outline")
        while self.over():
            if self.base != skeleton:  # a demotion lengthens the summary: cost its bound
                self.tokens += skeleton[0] - self.base[0]
                self.chars += skeleton[1] - self.base[1]
                self.base = skeleton
                continue
            if bodies:
                u = bodies.pop()
                b = self.blocks[u.path]
                b.f.bodies.remove(u)
            elif whole:
                b = self.blocks[whole.pop().path]
                b.f.mode = "outline" if b.f.outline else "left_out"
                if b.f.outline:
                    bisect.insort(outlines, b.f, key=lambda f: (-f.score, f.path))
            elif outlines:
                b = self.blocks[outlines.pop().path]
                b.f.mode = "left_out"
            else:
                return  # every file left out: `minimum_budget` kept room for the rest
            self._remeasure(b)

    def _remeasure(self, b: _Block) -> None:
        self.tokens, self.chars = self.tokens - b.tokens, self.chars - b.chars
        if b.f.mode == "left_out":
            del self.blocks[b.f.path]
            self.tokens, self.chars = self.tokens - self.left.tokens, self.chars - self.left.chars
            self.left.add([b.f])
            self.tokens, self.chars = self.tokens + self.left.tokens, self.chars + self.left.chars
        else:
            b.measure()
            self.tokens, self.chars = self.tokens + b.tokens, self.chars + b.chars

    def top_up(self) -> None:
        """Every body not carried that still fits, by fan-in, at its exact cost."""
        for u in _by_fan_in(
            u
            for b in self.blocks.values()
            if b.f.mode == "outline"
            for u in b.f.units
            if u in b.body_len and u not in b.f.bodies
        ):
            b = self.blocks[u.path]
            step = math.ceil((b.text_len + b.body_len[u] + 2) / b.rate) + b.head_tokens - b.tokens
            if not self.over(step, b.body_len[u]):
                b.f.bodies.append(u)
                b.text_len += b.body_len[u]
                self.tokens += step
                self.chars += b.body_len[u]

    def render(self, scope: Scope, unread: int) -> Fitted:
        out: list[dict[str, Any]] = []
        for path in sorted(self.blocks):
            b = self.blocks[path]
            f = b.f
            f.bodies.sort(key=lambda u: u.start_line)
            text = outline_text(f.outline, f.bodies, b.lines) if f.mode == "outline" else f.text
            out.append(
                {"path": path, "blob": f.blob, "mode": f.mode, "tokens": b.tokens, "text": text}
            )
        left = self.left
        outlined = [r["path"] for r in out if r["mode"] == "outline"]
        first = min(outlined + left.paths, default="")
        child_tokens: dict[str, int] = {}
        base = base_dir(scope.prefix)
        for path in left.paths:
            if (c := child_of(base, path)) != base:
                child_tokens[c] = child_tokens.get(c, 0) + left.rows[path][0]["tokens"]
        said = summary(
            scope,
            self.budget,
            full=len(out) - len(outlined),
            outline=len(outlined),
            bodies=sum(len(self.blocks[p].f.bodies) for p in outlined),
            left=len(left.paths),
            unread=unread,
            first=first,
            child=min(child_tokens, key=lambda c: (-child_tokens[c], c), default=""),
        )
        return Fitted(out, left.shown_rows(), len(left.paths), self.tokens, said)


def fit_rows(
    rows: Sequence[dict[str, Any]], *, tokens: int | None, chars: int | None
) -> list[dict[str, Any]]:
    """The longest prefix of `rows` whose JSON list fits `tokens` (compact, estimated)
    and `chars` (ASCII-escaped); None is no bound."""
    compact = ascii_ = 2
    for i, row in enumerate(rows):
        compact += len(json.dumps(row, separators=(",", ":"), ensure_ascii=False)) + (i > 0)
        ascii_ += reply_chars(row) + 2 * (i > 0)
        if (tokens is not None and compact // 4 > tokens) or (chars is not None and ascii_ > chars):
            return list(rows[:i])
    return list(rows)
