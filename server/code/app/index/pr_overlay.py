"""A pull request's post-image, or the edited files of a checkout, as a transient overlay
on the index.

The index describes the branch tip. A PR that ADDS a function has no row for
it: `code.impact` cannot seed from it, `code.callers` cannot find it, and the
call sites the PR itself introduces are edges nobody wrote. This module
parses the PR's post-image files with the same
tree-sitter extractors the ingest runs, classifies each function as `added`
(no indexed row of that qualified name in the changed paths), `modified` (a
new-side hunk overlaps its span) or `unchanged`, and binds the files' call
sites against the index's name table WITH the PR's own definitions added —
so an added function is a seed and a caller inside the PR is an edge.

The post-image comes from one of two places. A caller holding the PR's checkout
sends it (`pr_files` / `pr_diff`, set for the request by `reads_post_image`):
then no diff is read from git, so any Loom on the service places the PR's
lines, one with no mirror (yet) included; the brief of an open PR still reads
the indexed head's blobs for drift. Otherwise it is `refs/pull/N/head` on the
bare mirror, diffed against its merge-base with the entry's branch.

The edited files of a checkout (`working_files`) are sent the same way, belong to no pull
request and are read through `working_image`, which first refuses files of another repository.

A deleted file, and a changed file whose calls were all listed, is replaced: its index rows
are hidden and its edges are those of its new text (`overlay_merge.merge_file`), so a call
the PR deletes is gone and one it moves has its new line. Any other changed file keeps its
index rows, and `PrOverlay.unused` says why. A call that still names a definition the PR
removes stays, with `resolved: false`.

Nothing is written. The read paths put the overlay's rows in place of the index's at
request time (`apply_overlay`) and say so (`overlay: true`). An overlay edge is a
parser-tier edge like any other: a seed in a replaced file is one the compiler tier does
not cover (`treesitter_only_files`), and the declined calls of that file are those of its
new text.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, NamedTuple, cast

from server.code.api.models_common import CHANGES_MAX
from server.code.app.common import record_code_overlay
from server.code.domain.extract.registrations import (
    MAX_SOURCE_BYTES,
    Registration,
    registrations,
)
from server.code.domain.index.overlay_merge import (
    OVERLAY_TIER,
    SURE,
    CallSite,
    Definition,
    FileMerge,
    NameTable,
    OverlayChange,
    OverlayEdge,
    SentText,
    bare,
    build_constrained,
    lost_definitions,
    merge_file,
    norm,
)
from server.code.domain.index.remote import entry_tag
from server.code.domain.python_names import root_qualified_name
from server.code.store.index import prefer_scip_edges
from server.core.errors import WrongRepositoryError
from server.core.ttl_cache import TtlCache
from server.memory.domain.request_repo import current_request_repo
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape
from server.settings import settings

logger = logging.getLogger("loom.code_index.pr_overlay")

MAX_FILES = 50
MAX_DIFF_BYTES = 1_500_000
MAX_NAMES = 8000
NAME_CHUNK = 2000
# not a setting: the deleted files compared with the index; the note counts the rest
DELETED_MAX = 200
# not a setting: the removed definitions one statement looks up; the note counts the rest
LOST_MAX = 500
MISS_NAMES = 1000  # names one read of declined calls takes
# not a setting: a bound on one such read; a declined call past it is taken as added
MISS_ROWS = 50_000
# The kinds of definition besides a function that a call or a base list can name
TYPE_KINDS = ("class", "struct", "interface", "enum", "type", "trait", "record")
# not a setting: a coding agent's hook asks after each edit and stops waiting after a few
# seconds; the parse one ask leaves running is kept for the next
WORKING_PARSE_WINDOW_S = 1.0
# The budget shape of a request that sends a working tree (OP_SHAPE_BUDGETS_P99_MS)
WORKING_SHAPE = "working_tree"
_CACHE_MAX = 64
_HUNK_RE = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

HEAD_NOT_IN_MIRROR = "head_not_in_mirror"
NO_REPO = "no_repo_entry"
NO_MERGE_BASE = "no_merge_base"
# In a live overlay's note: changed files a later request may still read
NOT_REACHED = "not reached"
# There too: the changed files' index rows did not read, so their calls are the parsed ones
INDEX_ROWS_UNREAD = "index rows of the changed files unread; a call may be missing"
# What starts a part of the note a brief's verdict does not rest on
_NOT_IN_BRIEF = ("calls of ", "callers of ")
# Why a changed file keeps its index rows (`PrOverlay.unused`)
LANGUAGE = "language"  # its calls cannot be listed
NOT_PARSED = "not_parsed"  # no text, or its parse, its calls or their binding failed
BUSY = "busy"  # its parse, or the binding of its calls, did not end in the request's time
TOO_LARGE = "too_large"
OVER_CAP = "over_cap"  # past the first MAX_FILES, or past the cut of the diff
# A Loom with no git mirror and no post-image in the request: `mirrors.history_dir`
# answers `no_git_mirror: …` while the mirror is not here, and `no_git_history: …` on a
# host that keeps none (LOOM_GIT_HISTORY=none).
NO_GIT_MIRROR = "no_git_mirror"
NO_GIT_HISTORY = "no_git_history"
# The overlay could not be read: a mirror or store read failed, or its load raised.
LOAD_FAILED = "error"
# `overlay_head_sha` of a post-image sent without its head commit, and of a working tree,
# before the first characters of the text's digest.
POSTED_PREFIX = "posted:"
WORKING_PREFIX = "working:"
# In an open brief's `overlay_note`: the overlay parsed another head than the brief's diff.
HEAD_MOVED = "head moved"


def overlay_off(note: str) -> bool:
    """Whether an `overlay_note` is why the overlay was off (`PrOverlay.reason`), not what
    a live overlay left out (`_note_left_out`)."""
    off = (NO_REPO, HEAD_NOT_IN_MIRROR, NO_MERGE_BASE, LOAD_FAILED)
    return note in off or note.startswith((NO_GIT_MIRROR, NO_GIT_HISTORY))


def note_may_change(note: str) -> bool:
    """Whether an `overlay_note` names what a later read may change: the overlay was off,
    a changed file was not reached (its parse time spent, or its parse could not run
    here), the index rows did not read, or another head was parsed. A file over the size
    cap, or whose parse raised or ran past its limits, reads the same way again, so a note
    of that alone is not."""
    causes = (NOT_REACHED, INDEX_ROWS_UNREAD, HEAD_MOVED)
    return overlay_off(note) or any(cause in note for cause in causes)


def brief_note(note: str) -> str:
    """An `overlay_note` without what only the edges of a live overlay, or a working tree's
    `overlay_changes`, lack: a brief judges the lines the PR changes, and names the changed
    files it did not read by its own caps."""
    return "; ".join(p for p in note.split("; ") if not p.startswith(_NOT_IN_BRIEF))


@dataclass(frozen=True)
class OverlaySymbol:
    symbol_id: str
    qualified_name: str
    name: str
    kind: str
    signature: str
    path: str
    start_line: int
    end_line: int
    status: str  # added | modified | unchanged

    def row(self) -> dict[str, Any]:
        """The shape `CodeRepo.functions_for_paths` returns, tier `overlay`."""
        return {
            "symbol_id": self.symbol_id,
            "qualified_name": self.qualified_name,
            "name": self.name,
            "signature": self.signature,
            "path": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "tier": OVERLAY_TIER,
            "kind": self.kind,
            "overlay_status": self.status,
        }


Kind = Literal["pr", "working"]


@dataclass
class PrOverlay:
    pr_number: int  # 0 for a working tree
    head_sha: str = ""
    base_sha: str = ""
    changed_paths: list[str] = field(default_factory=list)
    diff: str = ""
    hunks: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    symbols: list[OverlaySymbol] = field(default_factory=list)  # functions and methods
    types: list[OverlaySymbol] = field(default_factory=list)  # definitions of `TYPE_KINDS`
    edges: list[OverlayEdge] = field(default_factory=list)
    reason: str = ""  # '' when the overlay is live
    note: str = ""  # what a live overlay left out
    unreached: int = 0  # changed files whose parse it did not get back: a later request reads them
    # The changed files whose post-image parsed whole, within its limits: `symbols` holds
    # every function of each, so a line the diff adds there sits in one of them or in none
    parsed: list[str] = field(default_factory=list)
    # The deleted files and the changed ones whose calls were all listed: `edges` holds
    # their edges, and `apply_overlay` hides their index rows
    replaced: frozenset[str] = frozenset()
    # The ids of the definitions the PR removes, which calls from other files still name
    gone: frozenset[str] = frozenset()
    changes: tuple[OverlayChange, ...] = ()  # of the calls in `replaced`, by path and line
    changes_known: bool = False  # each file in `replaced` was compared with its index rows
    # replaced path -> its calls that the extractor or the index declined
    misses: dict[str, tuple[CallSite, ...]] = field(default_factory=dict)
    # replaced path -> what its text registers, in place of its `code_registrations` rows,
    # which stay when that could not be read
    registrations: dict[str, tuple[Registration, ...]] = field(default_factory=dict)
    # changed file that keeps its index rows -> why (`LANGUAGE` and the reasons below it)
    unused: dict[str, str] = field(default_factory=dict)
    moves_known: bool = True  # False: git did not say which deleted files moved
    kind: Kind = "pr"

    @property
    def ok(self) -> bool:
        return not self.reason and bool(self.head_sha)

    @property
    def added(self) -> list[OverlaySymbol]:
        return [s for s in self.symbols if s.status == "added"]

    @property
    def registrations_unread(self) -> frozenset[str]:
        """The replaced paths whose text's registrations could not be read, which an
        answer that lists registrations notes: their `code_registrations` rows describe
        the indexed text."""
        return self.replaced.difference(self.registrations)

    def symbols_named(self, name: str) -> list[OverlaySymbol]:
        """The definitions of the PR's post-image that `name` names (`symbols_named`)."""
        return symbols_named([*self.symbols, *self.types], name)

    def disclosure(self, changes: Sequence[OverlayChange] = ()) -> dict[str, Any]:
        """The answer's overlay fields; `changes` are those of the hops it walked, listed for
        a working tree."""
        return {
            "overlay": self.ok,
            "overlay_head_sha": self.head_sha if self.ok else "",
            "overlay_added": len(self.added) if self.ok else 0,
            "overlay_note": self.reason or self.note,
            **(
                working_disclosure(self.unused, changes, known=self.changes_known)
                if self.kind == "working"
                else {}
            ),
        }


def scoped_key_matches(key: str, kind: str, requested: str) -> bool:
    """A local key includes its owner. A quoted key containing :: still needs one."""
    if kind == "local_function":
        return "::" in requested
    return "::" not in key or requested.endswith("::" + key)


def symbols_named[S: Any](symbols: Collection[S], name: str) -> list[S]:
    """The definitions among `symbols` that `name` names: by the exact qualified name, else a
    `::`-suffix of it, else the bare name, else `Job.step` for `Job::step`, as
    `CodeRepo.symbols_by_name` reads one."""
    name = name.strip()
    if not name:
        return []
    out = [s for s in symbols if s.qualified_name == name]
    if not out:
        out = [
            s
            for s in symbols
            if s.qualified_name.endswith("::" + name)
            and scoped_key_matches(s.name, getattr(s, "kind", ""), name)
        ]
    if not out and "::" not in name:
        out = [s for s in symbols if s.name == name]
        if not out and "." in name:
            return symbols_named(symbols, name.replace(".", "::"))
    # A native namespace of this name does not rule out a Python import.
    if root := root_qualified_name(name if "::" in name else name.replace(".", "::")):
        out.extend(s for s in symbols if s.qualified_name == root)
    return out


# The keys of `working_disclosure`, for a reader of an op's answer that imports no wire
# model: the brief builder copies them from its impact read.
WORKING_FIELDS = (
    "overlay_unused",
    "overlay_changes",
    "overlay_changes_more",
    "overlay_changes_known",
)


def working_disclosure(
    unused: Mapping[str, str], changes: Sequence[OverlayChange], *, known: bool
) -> dict[str, Any]:
    """The answer fields of `_WorkingTreeOut`."""
    return {
        "overlay_unused": [{"path": p, "reason": why} for p, why in unused.items()],
        "overlay_changes": [
            {
                "change": c.change,
                "path": c.path,
                "line": c.line,
                "was_line": c.was_line,
                "caller": c.caller,
                "callee": c.callee,
            }
            for c in changes[:CHANGES_MAX]
        ],
        "overlay_changes_more": max(0, len(changes) - CHANGES_MAX),
        "overlay_changes_known": known,
    }


@dataclass(frozen=True)
class PostImage:
    """An open PR's post-image, or the edited files of a checkout (`kind` working), as its
    caller sent it: changed files' text and their diff. Lives for one request."""

    pr_number: int  # 0 for a working tree
    files: dict[str, str]
    diff: str
    head_sha: str = ""
    base_sha: str = ""
    kind: Kind = "pr"
    deleted: tuple[str, ...] = ()  # those the caller names; the diff names its own

    @functools.cached_property
    def digest(self) -> str:
        h = hashlib.sha256(f"{self.kind}\0".encode())
        for path in sorted(self.files):
            h.update(_utf8(path) + b"\0" + _utf8(self.files[path]) + b"\0")
        for path in sorted(self.deleted):
            h.update(b"\0" + _utf8(path))
        h.update(b"\0\0" + _utf8(self.diff))
        return h.hexdigest()

    def head(self) -> str:
        """The head an answer names: the caller's commit, else a label of what it sent."""
        prefix = WORKING_PREFIX if self.kind == "working" else POSTED_PREFIX
        return self.head_sha or f"{prefix}{self.digest[:12]}"

    def changed_paths(self) -> list[str]:
        """The paths the diff names, in its order; the sent files' when it names none. A
        working tree's diff may leave out a new file, so its files and deleted paths
        follow."""
        named = diff_paths(self.diff)
        if self.kind == "working":
            return list(dict.fromkeys([*named, *self.files, *self.deleted]))
        return named or list(self.files)

    def deleted_paths(self) -> dict[str, str]:
        """The paths the caller names as deleted, then those its diff removes, in the shape of
        `deleted_paths`: the diff says where a file it renames moved to."""
        return dict.fromkeys(self.deleted, "") | deleted_paths(self.diff)

    async def read(self, path: str) -> bytes | None:
        """The text sent for `path`, as a mirror read gives it; None when none was."""
        text = self.files.get(path)
        return None if text is None else _utf8(text)


def _utf8(text: str) -> bytes:
    """JSON can carry half of a surrogate pair, which UTF-8 cannot: it reads as `?`."""
    return text.encode(errors="replace")


_POSTED: ContextVar[PostImage | None] = ContextVar("loom_pr_post_image", default=None)


def posted(pr_number: int) -> PostImage | None:
    """The post-image this request sent for `pr_number`, if any."""
    img = _POSTED.get()
    return img if img is not None and img.kind == "pr" and img.pr_number == int(pr_number) else None


@contextmanager
def index_alone() -> Iterator[None]:
    """Reads inside answer from the index alone: those of a namespace that the text this
    request sent is not of."""
    token = _POSTED.set(None)
    try:
        yield
    finally:
        _POSTED.reset(token)


def has_working() -> bool:
    """Whether this request sent a working tree."""
    img = _POSTED.get()
    return img is not None and img.kind == "working"


def working_image(org: str, ns: str) -> PostImage | None:
    """The working tree this request sent, for a read of `ns`; None when it sent none. The
    only way to its files: `check_working_scope` runs before any of them is parsed."""
    from server.code.domain.index.repos import repo_for_namespace

    if not has_working():
        return None
    img = cast("PostImage", _POSTED.get())
    try:
        check_working_scope(repo_for_namespace(org, ns), img)
    except WrongRepositoryError:
        record_code_overlay(kind=img.kind, outcome="refused")
        raise
    return img


def sent_image(org: str, ns: str, pr_number: int) -> PostImage | None:
    """What this request sent in place of a read of the mirror: its working tree, checked as
    `working_image` checks it, or the post-image of `pr_number`."""
    return working_image(org, ns) or posted(pr_number)


def check_working_scope(cfg: Any, img: PostImage) -> None:
    """Refuse a working tree that the namespace of the registry entry `cfg` does not index:
    a parse of another repository's file would hide this one's rows at the same path. The
    client names the checkout's repository in `X-Loom-Repo`; without it, or for an entry
    with no remote to compare, the paths alone decide."""
    from server.code.domain.index.repos import require_registry_read

    if cfg is None:
        require_registry_read()  # an unread registry holds no entry yet: 503
        raise WrongRepositoryError("no repository is configured for this namespace")
    asked, own = current_request_repo(), entry_tag(cfg.git_remote, cfg.repo)
    if asked and own and own != f"repo:{asked}":
        raise WrongRepositoryError("the sent files are from another repository than this namespace")
    prefixes = tuple(cfg.path_prefixes)
    for path in (*img.files, *img.deleted):
        if prefixes and not path.startswith(prefixes):
            raise WrongRepositoryError(f"{path!r} is outside the paths this namespace indexes")


def post_image_of(inp: Any) -> PostImage | None:
    """The post-image an op input carries (`pr_files` / `pr_diff`), or its working tree
    (`working_files`, `working_deleted`, `working_diff`), or None."""
    working = dict(getattr(inp, "working_files", None) or {})
    deleted = tuple(getattr(inp, "working_deleted", None) or ())
    if working or deleted:
        return PostImage(
            pr_number=0,
            files=working,
            diff=str(inp.working_diff),
            kind="working",
            deleted=deleted,
        )
    files = dict(getattr(inp, "pr_files", None) or {})
    diff = str(getattr(inp, "pr_diff", "") or "")
    if not (files or diff):
        return None
    return PostImage(
        pr_number=int(getattr(inp, "pr_number", 0) or 0),
        files=files,
        diff=diff,
        head_sha=str(getattr(inp, "pr_head_sha", "") or "").strip().lower(),
        base_sha=str(getattr(inp, "pr_base_sha", "") or "").strip().lower(),
    )


def reads_post_image[H: Callable[..., Awaitable[Any]]](handler: H) -> H:
    """Make the input's post-image, or its working tree, the request's for the handler's run,
    so every overlay read inside it (the brief's nested impact read too) parses what the
    caller sent. An input without one leaves an outer request's in place."""

    @functools.wraps(handler)
    async def run(inp: Any, *args: Any, **kwargs: Any) -> Any:
        img = post_image_of(inp)
        if img is None:
            return await handler(inp, *args, **kwargs)
        token = _POSTED.set(img)
        try:
            return await handler(inp, *args, **kwargs)
        finally:
            _POSTED.reset(token)
            if img.kind == "working":
                # last: a parse outweighs the shape the handler notes for its answer
                note_budget_shape(WORKING_SHAPE)

    return run  # type: ignore[return-value]


def diff_paths(diff: str) -> list[str]:
    """Every path a unified diff names (`diff --git a/x b/y`, both sides), in
    order: a deleted file is named although it has no post-image."""
    out: list[str] = []
    for line in diff.splitlines():
        if not line.startswith("diff --git "):
            continue
        for part in line[len("diff --git ") :].split(" "):
            p = part[2:] if part.startswith(("a/", "b/")) else part
            if p and p != "/dev/null" and p not in out:
                out.append(p)
    return out


def deleted_paths(diff: str) -> dict[str, str]:
    """The paths a unified diff removes, in order, each with the path its file moved to: ''
    for a deleted file's, the new path for a renamed one's."""
    out: dict[str, str] = {}
    path = ""
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            # `a/<path> b/<path>`: a deletion names one path twice, whatever it holds. A path
            # that git quotes is not read, so its rows stay
            both = line[len("diff --git ") :]
            path = both[2 : len(both) // 2] if both.startswith("a/") else ""
        elif path and (line.startswith("deleted file mode") or line == "+++ /dev/null"):
            out[path] = ""
        elif line.startswith("rename from "):
            path = line[len("rename from ") :]
        elif path and line.startswith("rename to "):
            out[path] = line[len("rename to ") :]
    return out


# ---- pure pieces ---------------------------------------------------------------


def new_side_hunks(diff: str) -> dict[str, list[tuple[int, int]]]:
    """path → NEW-side line ranges from `+++ b/…` headers and `@@` hunks
    (a `-U0` diff makes the ranges exactly the changed lines)."""
    ranges: dict[str, list[tuple[int, int]]] = {}
    path = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            p = line[4:].strip()
            p = p[2:] if p.startswith("b/") else p
            path = "" if p == "/dev/null" else p
            if path:
                ranges.setdefault(path, [])
        elif path and line.startswith("@@"):
            m = _HUNK_RE.match(line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2) or 1)
                ranges[path].append((start, max(start, start + count - 1)))
    return ranges


def cut_diff(diff: str, max_bytes: int) -> tuple[str, bool]:
    """Cut at a file boundary when longer than `max_bytes` (the conventions diff's
    rule)."""
    if len(diff) <= max_bytes:
        return diff, False
    cut = diff.rfind("\ndiff --git ", 0, max_bytes)
    return (diff[:cut] if cut > 0 else diff[:max_bytes]), True


def classify_symbols(
    pf_symbols: list[Any],
    indexed: set[str],
    hunks: list[tuple[int, int]],
    kinds: Collection[str] = ("function", "method"),
) -> list[OverlaySymbol]:
    """The post-image definitions of `kinds` in one file against the qualified names the
    index defines anywhere (`indexed`, from the name-keyed side table — a
    point read, so a hub file cannot starve the answer): `added` when the
    index holds no definition of the qualified name, `modified` when a
    new-side hunk overlaps the span, else `unchanged`. A second definition
    of a name the index already has is not `added`: the index's row is the
    seed the walk continues from."""
    from server.code.domain.extract.treesitter import symbol_id

    out: list[OverlaySymbol] = []
    for s in pf_symbols:
        if s.kind not in kinds or not getattr(s, "has_body", True):
            continue
        if s.qualified_name not in indexed:
            status = "added"
        elif any(a <= s.end_line and b >= s.start_line for a, b in hunks):
            status = "modified"
        else:
            status = "unchanged"
        out.append(
            OverlaySymbol(
                symbol_id=symbol_id(s.qualified_name, s.signature),
                qualified_name=s.qualified_name,
                name=s.name,
                kind=s.kind,
                signature=s.signature,
                path=s.path,
                start_line=int(s.start_line),
                end_line=int(s.end_line),
                status=status,
            )
        )
    return out


def merge_name_table(
    master: NameTable,
    symbols: list[OverlaySymbol],
) -> NameTable:
    """The index's name table plus the PR's definitions the index lacks — a
    qualified name the table already holds keeps the index's id, so a call
    to an existing function binds to the row the walk can continue from."""
    table = {k: list(v) for k, v in master.items()}
    for s in symbols:
        cands = table.setdefault(s.name, [])
        if not any(c[1] == s.qualified_name for c in cands):
            cands.append((s.symbol_id, s.qualified_name, s.kind))
    return table


@dataclass(frozen=True, slots=True)
class Merged:
    """The edges of one hop with an overlay applied, and what the PR changed among them."""

    rows: list[dict[str, Any]]
    changes: tuple[OverlayChange, ...]


def apply_overlay(
    rows: list[dict[str, Any]],
    overlay: PrOverlay | None,
    frontier: Collection[str],
    *,
    direction: str,
    kinds: Collection[str] = (),
    min_confidence: float = 0.0,
) -> Merged:
    """`rows`, one hop of index edges from `frontier`, as the PR leaves them: the overlay's
    edges first, so a cut at the answer's size keeps them, then the index's of every path
    the overlay does not replace. `kinds` (all when empty) and `min_confidence` are the
    hop's own filters. A call to a definition the PR removes carries `resolved: False`."""
    if overlay is None or not overlay.ok:
        return Merged(rows, ())
    near, near_change = (
        ("to_symbol_id", "to_id") if direction == "callers" else ("from_symbol_id", "from_id")
    )
    wanted = set(frontier)
    kept = [r for r in rows if str(r["path"]) not in overlay.replaced]
    # a changed file that keeps its rows has parsed edges too: a call both hold counts once
    carried = {_edge_key(r) for r in kept}
    sent = [
        row
        for e in overlay.edges
        if getattr(e, near) in wanted
        and (not kinds or e.edge_kind in kinds)
        and e.confidence >= min_confidence
        and _edge_key(row := e.row()) not in carried
    ]
    changes = [c for c in overlay.changes if getattr(c, near_change) in wanted]
    out = []
    for r in (*sent, *kept):
        if str(r["to_symbol_id"]) in overlay.gone and not _bound_in_own_file(r):
            r = {**r, "resolved": False}
            changes.append(_unresolved(r))
        out.append(r)
    return Merged(out, tuple(changes))


def _bound_in_own_file(r: dict[str, Any]) -> bool:
    """Whether the index bound a C or C++ call to a definition in the caller's file. These
    names hold no file: every file's `static void usage()` has one id, of which the index
    keeps one file, so the change can remove that one and not the one this call names."""
    from server.code.app.index.ingest_parse import detect_lang

    return (
        str(r["tier"]) == "treesitter"
        and float(r["confidence"]) == 1.0
        and detect_lang(str(r["path"]), b"") == "cpp"
    )


def _edge_key(r: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(r["edge_kind"]),
        str(r["from_qualified_name"]),
        str(r["to_qualified_name"]),
        str(r["path"]),
    )


def _unresolved(r: dict[str, Any]) -> OverlayChange:
    line = int(r["line"])
    return OverlayChange(
        change="unresolved",
        path=str(r["path"]),
        line=line,
        was_line=line,
        caller=str(r["from_qualified_name"]),
        callee=str(r["to_qualified_name"]),
        from_id=str(r["from_symbol_id"]),
        to_id=str(r["to_symbol_id"]),
    )


def _past_cut(diff: str, read: Mapping[str, object], prefixes: tuple[str, ...]) -> dict[str, str]:
    """The files of the whole `diff` that its cut left out of `read`, as `PrOverlay.unused`."""
    hunks = new_side_hunks(diff)
    return {p: OVER_CAP for p in parsable_paths(list(hunks), prefixes, hunks) if p not in read}


def parsable_paths(
    paths: list[str],
    prefixes: tuple[str, ...],
    hunks: dict[str, list[tuple[int, int]]],
) -> list[str]:
    """The changed paths worth parsing: post-image files (a path with a
    `+++` header — a deletion has none) under the indexed prefixes."""
    present = set(hunks)
    return [p for p in paths if p in present and (not prefixes or p.startswith(prefixes))]


# ---- the load ------------------------------------------------------------------

# One overlay per what it depends on, so any of those moving misses at once:
#   ("<org>/<ns>@<mirror>", PR, PR head, target branch tip, indexed commit, state
#    generation, path scope, diff cut)
# The tip fixes the merge-base and so the diff; the indexed commit and the state generation
# (`CodeRepo.state_generation`, which moves when a reconcile or a compiler-tier apply
# rewrites the name table at the same commit) fix the name table that classifies the
# functions and binds the calls; the scope and the cut fix which files and how much of the
# diff is read. A posted post-image keys on
#   ("posted:<org>/<ns>", PR, content digest, head, base, indexed commit, state generation,
#    path scope)
# An overlay whose indexed commit or state generation did not read is not kept; a mirror
# read whose indexed commit does not read is not placed (`history_bound.pull_tips`). A
# working tree keys as a posted post-image does: its digest holds its kind.
_CACHE: TtlCache[tuple[Any, ...], PrOverlay] = TtlCache(
    lambda: settings.code_pr_overlay_cache_ttl_s, name="code.pr_overlay", maxsize=_CACHE_MAX
)


def reset_cache_for_tests() -> None:
    _CACHE.clear()
    _RUNNING.clear()
    _BINDING.clear()
    _FILE_FACTS.clear()
    _FILE_EDGES.clear()
    _NAMES.clear()


async def load_pr_overlay(
    repo: Any,
    org: str,
    ns: str,
    *,
    git_dir: str,
    pr_number: int,
    branch: str,
    path_prefixes: tuple[str, ...] = (),
    diff_max_bytes: int = MAX_DIFF_BYTES,
) -> PrOverlay:
    """The overlay of one PR from the mirror. A head the mirror lacks, a PR merged after
    the indexed head (`history_bound.pull_tips`: the same answer), or a range with no
    merge-base, returns an overlay whose `reason` says so and whose `ok` is False; a
    failed head, merge-base or diff read returns one whose `reason` is `error`
    (`LOAD_FAILED`), noted and not cached. A failed read of a changed file raises, and
    the caller answers `error` for it (`edges._pr_overlay`). Cached for
    `code_pr_overlay_cache_ttl_s` under everything the result depends on (`_CACHE`), so
    the brief's impact read parses once, unless it left changed files unreached. The
    branches of one repository share the mirror, so the key carries the namespace the
    overlay classifies against and the target branch's tip."""
    from server.code.app.index import gitrepo, history_bound

    ov = PrOverlay(pr_number=int(pr_number))
    if not git_dir:
        ov.reason = NO_REPO
        return ov
    try:
        head, tip, index_head = await history_bound.pull_tips(
            repo, org, ns, git_dir, branch, pr_number
        )
    except Exception as e:  # noqa: BLE001 — a head the mirror or the store cannot place is not read
        logger.warning("pr_overlay: head of PR %s not placed: %s", pr_number, e)
        degradations.partial("code_index", "pr_head_unread", e)
        ov.reason = LOAD_FAILED
        return ov
    if not head:
        ov.reason = HEAD_NOT_IN_MIRROR
        return ov
    ov.head_sha = head
    if not tip:  # the mirror lacks the branch
        ov.reason = NO_MERGE_BASE
        return ov
    generation = await _state_generation(repo, org, ns)
    key = (
        (
            f"{org}/{ns}@{git_dir}",
            int(pr_number),
            head,
            tip,
            index_head,
            generation,
            path_prefixes,
            diff_max_bytes,
        )
        if generation is not None
        else None
    )
    hit = _CACHE.get(key) if key else None
    if hit is not None:
        record_code_overlay(kind="pr", outcome="hit")
        return hit
    try:
        base = await gitrepo.merge_base(git_dir, head, tip)
    except gitrepo.GitError as e:
        logger.info("pr_overlay: merge base of PR %s not read: %s", pr_number, e)
        degradations.partial("git_mirror", "merge_base_unread", e)
        ov.reason = LOAD_FAILED
        return ov
    if not base:
        ov.reason = NO_MERGE_BASE
        return ov
    ov.base_sha = base
    try:
        raw = await gitrepo.run(git_dir, "diff", "--no-renames", "-U0", base, head)
    except gitrepo.GitError as e:
        # no diff is no empty PR: off and not cached, so a later read reads it
        logger.info("pr_overlay: diff of PR %s failed: %s", pr_number, e)
        degradations.partial("git_mirror", "overlay_diff_unread", e)
        ov.reason = LOAD_FAILED
        return ov
    ov.diff, cut = cut_diff(raw, diff_max_bytes)
    ov.hunks = new_side_hunks(ov.diff)
    if cut:
        # the whole diff has no bound: off the event loop
        ov.unused = await asyncio.to_thread(_past_cut, raw, ov.hunks, path_prefixes)

    async def from_mirror(path: str) -> bytes | None:
        # a file over the cap raises BlobTooLarge, which `capped_read` catches
        return await gitrepo.show_file(
            git_dir, head, path, max_bytes=settings.code_ingest_max_file_bytes
        )

    with degradations.unit():
        deleted = await _changed_in_mirror(ov, git_dir)
        await _parse_post_image(
            repo,
            org,
            ns,
            ov,
            read=from_mirror,
            path_prefixes=path_prefixes,
            table_at=_table_at(index_head, generation),
            deleted=deleted,
        )
        # the next request finishes a partial one, or one a failed read left smaller
        if key and not ov.unreached and degradations.keepable():
            _CACHE.put(key, ov)
    _record_built(ov)
    return ov


async def _changed_in_mirror(ov: PrOverlay, git_dir: str) -> dict[str, str]:
    """The paths the PR removes, in the shape of `deleted_paths`: the mirror's diff has no
    renames, so git lists them apart. Sets `ov.changed_paths` too."""
    from server.code.app.index import gitrepo

    try:
        moves = await gitrepo.diff_paths_renamed(git_dir, ov.base_sha, ov.head_sha)
    except gitrepo.GitError as e:
        # the diff misses the files past its cut, and a moved one reads as deleted in it:
        # noted, so the overlay is not cached
        degradations.partial("git_mirror", "overlay_paths_unread", e)
        ov.moves_known = False
        deleted = deleted_paths(ov.diff)
        ov.changed_paths = [*ov.hunks, *deleted]
        return deleted
    ov.changed_paths = sorted({*moves, *filter(None, moves.values())})
    # a new path without a line in the diff is empty or binary: it has no calls
    return {
        old: new if new in ov.hunks or new in ov.unused else ""
        for old, new in moves.items()
        if new != old
    }


def _record_built(ov: PrOverlay) -> None:
    record_code_overlay(kind=ov.kind, outcome="partial" if ov.unused else "built")


async def load_posted_overlay(
    repo: Any,
    org: str,
    ns: str,
    img: PostImage,
    *,
    path_prefixes: tuple[str, ...] = (),
) -> PrOverlay:
    """The overlay of one PR, or of a working tree, from what its caller sent: no git read.
    The sent files are the post-image; the diff's hunks classify `modified` and
    its paths add the deletions. Cached for `code_pr_overlay_cache_ttl_s` under the
    content's digest and the rest of what the result depends on (`_CACHE`), so the calls
    of one review parse once, unless it left changed files unreached. Never raises."""
    started = time.monotonic()
    index_head = await _index_head(repo, org, ns)
    generation = await _state_generation(repo, org, ns)
    key = (
        (
            f"{POSTED_PREFIX}{org}/{ns}",
            int(img.pr_number),
            img.digest,
            img.head_sha,
            img.base_sha,
            index_head,
            generation,
            path_prefixes,
        )
        if index_head is not None and generation is not None
        else None
    )
    hit = _CACHE.get(key) if key else None
    if hit is not None:
        record_code_overlay(kind=img.kind, outcome="hit")
        return hit
    ov = PrOverlay(
        pr_number=int(img.pr_number),
        head_sha=img.head(),
        base_sha=img.base_sha,
        kind=img.kind,
        diff=img.diff,  # `PR_DIFF_MAX_CHARS` bounds it
        hunks=new_side_hunks(img.diff),
    )
    for path in img.files:
        ov.hunks.setdefault(path, [])  # a sent file is a post-image, in the diff or not
    ov.changed_paths = list(dict.fromkeys([*img.files, *diff_paths(img.diff), *img.deleted]))

    with degradations.unit():
        await _parse_post_image(
            repo,
            org,
            ns,
            ov,
            read=img.read,
            path_prefixes=path_prefixes,
            table_at=_table_at(index_head, generation),
            deleted=img.deleted_paths(),
            window_s=WORKING_PARSE_WINDOW_S if img.kind == "working" else None,
        )
        if key and not ov.unreached and degradations.keepable():
            _CACHE.put(key, ov)
    _record_built(ov)
    logger.debug(
        "pr_overlay: %d sent file(s), %d characters, read in %.0f ms",
        len(img.files),
        sum(map(len, img.files.values())),
        (time.monotonic() - started) * 1000,
    )
    return ov


class _Facts(NamedTuple):
    symbols: tuple[Any, ...]
    names: frozenset[str]  # the names it defines or calls
    timed_out: bool  # its parse ran past its limits
    degraded: bool = False  # its parse failed or ran past its limits: `symbols` is not all
    calls_failed: bool = False  # its calls could not be listed: it binds fewer edges
    # every call it writes; None when its language or its parse lists none
    sites: tuple[CallSite, ...] | None = None
    text: SentText = SentText()
    lang: str = ""  # '' when no parser reads it
    registrations: tuple[Registration, ...] | None = ()  # None: they could not be read

    def weight(self) -> int:
        """Bytes it holds, near enough for the cache's `maxweight`: a repository chooses the
        size of its files."""
        text = len(self.text.code) + len(self.text.quoted) + len(self.text.imported)
        rows = len(self.sites or ()) + len(self.registrations or ()) + len(self.text.go_selectors)
        return text + 500 * len(self.symbols) + 100 * rows


class _Edges(NamedTuple):
    """The edges of one post-image file and the calls the extractor declined."""

    found: tuple[OverlayEdge, ...] = ()
    misses: tuple[CallSite, ...] = ()
    failed: bool = False  # their extraction raised, which the same file and rows do again
    conversions: tuple[tuple[str, str, int], ...] = ()  # qualified caller, local type, line


@dataclass(slots=True)
class _Sent:
    """One changed file of the post-image as this request read it."""

    source: bytes
    digest: str
    pf: Any  # its parse; None when its facts were cached
    facts: _Facts
    edges: _Edges = _Edges()


# Per file, so a push that changes one file of a PR re-parses that file alone, for
# `code_pr_overlay_file_ttl_s`: a parse that raised or ran past its limits too, which the
# same content does again. No parse is kept: its tree is many times the size of the text,
# which is about what a file's facts hold.
# (path, content digest) -> its facts.
_FILE_FACTS: TtlCache[tuple[str, str], _Facts] = TtlCache(
    lambda: settings.code_pr_overlay_file_ttl_s,
    name="code.pr_file_facts",
    maxsize=512,
    weigh=_Facts.weight,
    maxweight=64 << 20,
)


# (path, content digest, digest of the name-table rows its names bind to) -> its edges.
_FILE_EDGES: TtlCache[tuple[str, str, str], _Edges] = TtlCache(
    lambda: settings.code_pr_overlay_file_ttl_s, name="code.pr_file_edges", maxsize=512
)
# (org, ns, (index head, state generation), name) -> the index's definitions of that name.
_NAMES: TtlCache[tuple[str, str, tuple[str, int], str], tuple[tuple[str, str, str], ...]] = (
    TtlCache(
        lambda: settings.code_pr_overlay_file_ttl_s, name="code.index_definitions", maxsize=200_000
    )
)
# (org, ns) -> (cache key, future) of the one overlay parse in progress for it in this
# server process (each web worker, `LOOM_WEB_WORKERS`, has its own)
_RUNNING: dict[tuple[str, str], tuple[Any, asyncio.Future[Any]]] = {}
# Overlay parses run here, not in the default executor, so they never hold back other
# threaded work; one thread, since parses run one at a time per process (`bounded_parse`):
# a queued job checks whether it is too late when it can start
_PARSE_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-overlay-parse")
# The files of a tree in hand are bound here, beside the parses: one at a time too, since
# binding takes as long as parsing and a working tree's request can leave many to finish
_BIND_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-overlay-bind")
# `_FILE_EDGES` key -> the job on that pool, queued or running, whose result it will hold
_BINDING: dict[tuple[str, str, str], asyncio.Future[_Edges]] = {}


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Names(NamedTuple):
    """The definitions the calls of the changed files can bind to."""

    table: NameTable  # the index's, and those the PR defines
    lost: frozenset[str] = frozenset()  # the ids of those the PR removes
    added: frozenset[str] = frozenset()  # the ids of those only the PR has

    def of(self, names: Collection[str]) -> _Names:
        """What a file that writes `names` can bind to."""
        table = {n: self.table[n] for n in names if n in self.table}
        ids = {d[0] for defs in table.values() for d in defs}
        return _Names(table, self.lost & ids, self.added & ids)

    def digest(self) -> str:
        """What a file's edges depend on besides its text."""
        h = hashlib.sha256()
        for n in sorted(self.table):
            for d in sorted(self.table[n]):
                state = "lost" if d[0] in self.lost else "added" if d[0] in self.added else ""
                h.update("\0".join((n, *d, state)).encode() + b"\n")
        return h.hexdigest()


async def _in_turn[T](
    scope: tuple[str, str],
    key: Any,
    deadline: float,
    store: Callable[[T], None],
    fn: Callable[..., T | None],
    *args: Any,
    hard_end: float | None = None,
) -> T | None:
    """`fn(*args)` on the parse pool, `store`d when it finishes with a result; None when
    `deadline` passes before it can start, `hard_end` (a parse deadline after `deadline`
    unless given) before it ends, or `fn` returns None, which is not stored. Parsing is CPU
    work: one overlay parse runs at a time per namespace in this process (`scope`; every
    parse also waits for the others across the process, `bounded_parse`), the event loop
    runs at each of the parser's reads, and a request asking for the key already running
    awaits that one."""
    while (current := _RUNNING.get(scope)) is not None and current[0] != key:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        await asyncio.wait({current[1]}, timeout=left)
    if current is not None:
        task = current[1]
    else:
        if time.monotonic() > deadline:
            return None
        # a request waits for its parse until one parse deadline after its own; a job the
        # full pool starts later than that is dropped unrun, also for a later request
        # that joined it (that file then counts as not reached for both)
        late = deadline + settings.code_parse_timeout_s
        context = contextvars.copy_context()

        def call() -> T | None:
            return None if time.monotonic() > late else context.run(fn, *args)

        task = asyncio.get_running_loop().run_in_executor(_PARSE_POOL, call)
        _RUNNING[scope] = (key, task)

        def finished(t: asyncio.Future[Any]) -> None:
            _RUNNING.pop(scope, None)
            if not t.cancelled() and t.exception() is None and t.result() is not None:
                store(t.result())  # kept even when every request waiting on it went away

        task.add_done_callback(finished)
    end = deadline + settings.code_parse_timeout_s if hard_end is None else hard_end
    done, _ = await asyncio.wait({task}, timeout=max(0.0, end - time.monotonic()))
    return cast("T", task.result()) if done else None


async def _file_facts(
    scope: tuple[str, str],
    path: str,
    source: bytes,
    digest: str,
    deadline: float,
    hard_end: float | None = None,
) -> tuple[Any, _Facts] | None:
    """(parsed file or None when cached, facts) of one post-image file; None when it is
    not cached and `deadline` passes before its parse can start, its parse has not ended
    by `hard_end` (`_in_turn`), or its parse could not run here, which a later read may
    change and none of which is kept. A parse that raised or ran past its limits is kept:
    the same content does so again."""
    key = (path, digest)
    hit = _FILE_FACTS.get(key)
    if hit is not None:
        return None, hit

    def keep(result: tuple[Any, _Facts]) -> None:
        _FILE_FACTS.put(key, result[1])

    return await _in_turn(
        scope,
        key,
        deadline,
        keep,
        _parsed_facts,
        path,
        source,
        hard_end=hard_end,
    )


class ParsedSymbols(NamedTuple):
    symbols: tuple[Any, ...]
    degraded: bool  # the parse raised or ran past its limits, as the same source does again
    lang: str  # '' when no parser reads the file
    kept: bool  # its facts, which are whole, were in the per-file cache: no parse ran
    code: str  # `SentText.code`; '' when its calls could not be listed
    registrations: tuple[Registration, ...] | None  # as `_Facts` has them


async def parse_symbols(
    org: str, ns: str, path: str, source: bytes, deadline: float, hard_end: float | None = None
) -> ParsedSymbols | None:
    """The symbols of one file as the ingest parses it, on the overlay's parse pool in the
    namespace's turn and through its per-file cache (`_file_facts`); None when `deadline`
    passes before the parse starts or `hard_end` (`_in_turn`) before it ends, or the parse
    could not run here, which a later read may change."""
    got = await _file_facts((org, ns), path, source, _digest(source), deadline, hard_end)
    if got is None:
        return None
    pf, facts = got
    kept = pf is None and not facts.degraded  # a parse that failed leaves no `pf` either
    return ParsedSymbols(
        facts.symbols, facts.degraded, facts.lang, kept, facts.text.code, facts.registrations
    )


def _parsed_facts(path: str, source: bytes) -> tuple[Any, _Facts] | None:
    """(the parse, its facts) of one file; None when the parse could not run here."""
    from server.code.app.index.ingest_parse import parse_timed_out, parse_with_outcome
    from server.code.domain.extract.edges_treesitter import collect_call_names
    from server.code.domain.extract.overlay_sites import (
        lane_names,
        lane_reference_sites,
        sent_text,
        sites_of,
    )

    pf, err, ran = parse_with_outcome(path, source)
    if not ran:
        return None
    if pf is None or err:
        return None, _Facts((), frozenset(), parse_timed_out(err), bool(err))
    names = {s.name for s in pf.symbols if s.kind in ("function", "method", *TYPE_KINDS)}
    calls_failed, sites, text = False, None, SentText()
    try:
        lane_sites = lane_reference_sites(pf)
        names |= collect_call_names(pf) | lane_names(pf, lane_sites)
        sites = sites_of(pf, lane_sites)
        if sites is not None:
            text = sent_text(pf)
    except Exception as e:  # noqa: BLE001 — a file whose calls cannot be listed binds nothing
        logger.debug("pr_overlay: calls of %s failed: %s", path, e)
        calls_failed = True
    facts = _Facts(
        tuple(pf.symbols),
        frozenset(names),
        False,
        calls_failed=calls_failed,
        sites=sites,
        text=text,
        lang=pf.lang,
        registrations=_registrations(pf, path, len(source)),
    )
    return pf, facts


def _registrations(pf: Any, path: str, size: int) -> tuple[Registration, ...] | None:
    """What the parsed file `path` of `size` bytes registers, as the ingest reads it; None
    when that cannot be read."""
    if size > MAX_SOURCE_BYTES or not settings.code_registration_facts:
        return ()
    try:
        return tuple(registrations(pf, path))
    except Exception as e:  # noqa: BLE001 — registrations never fail the file's symbols and calls
        logger.debug("pr_overlay: registrations of %s failed: %s", path, e)
        return None


def _parsed_edges(path: str, source: bytes, names: _Names) -> _Edges | None:
    """`_file_edges` of a file this request holds no parse of, whose cached facts hold
    something to bind: the same content parsed within its limits, so a parse of it that
    fails now (past its limits, raised, or could not run) is the machine's, not the file's,
    and None, which a later read may change."""
    from server.code.app.index.ingest_parse import parse_for_ingest

    pf, err = parse_for_ingest(path, source)
    return None if err or pf is None else _file_edges(pf, names)


def _file_edges(pf: Any, names: _Names) -> _Edges:
    """The calls and inherits edges of one post-image file, from its parse `pf`, bound
    against the definitions the ingest would let it bind to."""
    from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
    from server.code.domain.extract.overlay_sites import (
        declined_sites,
        gated_names,
        lane_call_edges,
        with_import_paths,
    )

    try:
        table = gated_names(pf, names.table, names.lost, names.added)
        edges, misses = extract_edges_and_misses(with_import_paths(pf, table), table, None)
        if pf.lang in {"typescript", "javascript"}:
            from server.code.domain.extract.ts_call_sites import script_calls

            edges, misses = script_calls(pf, edges, misses)
        conversions: tuple[tuple[str, str, int], ...] = ()
        if pf.lang == "go":
            from server.code.domain.extract.lang_go import go_type_uses

            calls = edges
            edges = go_type_uses(pf, calls)
            # The overlay lists every site. One edge can hold several on a line.
            conversions = tuple(
                (norm(e.from_qualified_name), e.to_qualified_name, e.line)
                for call, e in zip(calls, edges, strict=True)
                if e.edge_kind == "uses_type"
                for _ in call.site_ranges
            )
        edges = [*edges, *lane_call_edges(pf, table)]
        declined = declined_sites(pf, misses)
    except Exception as e:  # noqa: BLE001 — per file, never the overlay
        logger.debug("pr_overlay: edges of %s failed: %s", pf.path, e)
        return _Edges(failed=True)
    found = tuple(
        OverlayEdge(
            edge_kind=ed.edge_kind,
            from_symbol_id=ed.from_symbol_id,
            to_symbol_id=ed.to_symbol_id,
            from_qualified_name=ed.from_qualified_name,
            to_qualified_name=ed.to_qualified_name,
            path=ed.path,
            line=int(ed.line),
            confidence=float(ed.confidence),
        )
        for ed in edges
        if ed.edge_kind in ("calls", "inherits")
    )
    return _Edges(found, declined, conversions=conversions)


async def _parse_post_image(
    repo: Any,
    org: str,
    ns: str,
    ov: PrOverlay,
    *,
    read: Callable[[str], Awaitable[bytes | None]],
    path_prefixes: tuple[str, ...],
    table_at: tuple[str, int] | None,
    deleted: Mapping[str, str] = MappingProxyType({}),
    window_s: float | None = None,
) -> None:
    """Parse the post-image into `ov`, classifying and binding against the name table
    `table_at` names (`_table_at`; None: its answers are read, not kept), then merge the
    edges of the files it replaces with their index rows (`_merge_index`). `deleted` holds the
    paths the change removes, in the shape of `deleted_paths`. An overlay starts no parse once
    `code_pr_overlay_parse_window_s` have passed since it began, and with `window_s` it
    neither starts one nor waits for one, or for the binding of a file's calls, past that. A
    file over `code_ingest_max_file_bytes` is not parsed, as the ingest parses none; the note
    counts it when a brief would place its added lines (`diff.new_side_paths`)."""
    paths = parsable_paths(ov.changed_paths, path_prefixes, ov.hunks)
    ov.unused.update(dict.fromkeys(paths[MAX_FILES:], OVER_CAP))
    deadline = time.monotonic() + (window_s or settings.code_pr_overlay_parse_window_s)
    hard_end = deadline if window_s else None
    sent = await _read_files((org, ns), ov, paths[:MAX_FILES], read, deadline, hard_end)
    # one name-keyed read serves both questions: which post-image functions
    # the index already defines (classification) and what the files' call
    # sites may bind to (edges)
    names = sorted({n for f in sent.values() for n in f.facts.names})
    master_table = await _name_table(
        repo, org, ns, names, pr_number=ov.pr_number, table_at=table_at
    )
    indexed = {c[1] for cands in master_table.values() for c in cands}
    for p, f in sent.items():
        symbols, hunks = list(f.facts.symbols), ov.hunks.get(p, [])
        ov.symbols.extend(classify_symbols(symbols, indexed, hunks))
        ov.types.extend(classify_symbols(symbols, indexed, hunks, kinds=TYPE_KINDS))
    deleted = indexed_deletions(deleted, ov.hunks, ov.unused, path_prefixes)
    ov.replaced = _replaced_paths(ov, sent, deleted)
    index, left_out = await _index_rows(repo, org, ns, ov, sent, deleted)
    defined = [*ov.symbols, *ov.types]
    bindable = _Names(
        merge_name_table(master_table, defined),
        lost=frozenset[str]().union(*index.lost.values()) if index else frozenset(),
        added=frozenset(s.symbol_id for s in defined if s.status == "added"),
    )
    await _bind_files((org, ns), ov, sent, bindable, deadline, hard_end)
    ov.replaced = _replaced_paths(ov, sent, deleted)  # not a file whose calls did not bind
    stated = {p: sent[p].facts.registrations if p in sent else () for p in ov.replaced}
    ov.registrations = {p: facts for p, facts in stated.items() if facts is not None}
    left_out += await _merge_index(repo, org, ns, ov, sent, deleted, index)
    _note_left_out(ov, sent, left_out)


def indexed_deletions(
    deleted: Mapping[str, str],
    written: Collection[str],
    unused: dict[str, str],
    path_prefixes: tuple[str, ...],
) -> dict[str, str]:
    """`deleted` (`deleted_paths`) without the paths the change writes again (`written`) or
    the index does not hold, a file that moved out of the indexed prefixes as a deleted one.
    A file renamed as it was goes into `unused` when its text was not sent: its diff has no
    line of it."""
    out = {}
    for path, moved_to in deleted.items():
        if path in written or (path_prefixes and not path.startswith(path_prefixes)):
            continue
        if path_prefixes and not moved_to.startswith(path_prefixes):
            moved_to = ""
        if moved_to and moved_to not in written:
            unused.setdefault(moved_to, NOT_PARSED)
        out[path] = moved_to
    return out


def keeps_rows(path: str, moved_to: str, unused: Mapping[str, str]) -> bool:
    """Whether the old `path` of a file that moved keeps its index rows: its new text was not
    read, and nothing else has them. One that became a file of another language, whose calls
    cannot be listed (a document), has none any more."""
    from server.code.app.index.ingest_parse import detect_lang

    why = unused.get(moved_to, "")
    same_language = detect_lang(path, b"") == detect_lang(moved_to, b"")
    return bool(why) and (why != LANGUAGE or same_language)


def _replaced_paths(
    ov: PrOverlay, sent: Mapping[str, _Sent], deleted: Mapping[str, str]
) -> frozenset[str]:
    """The sent files whose calls are all known, and the deleted ones but for the old path of
    a file whose calls are not (`keeps_rows`), which any deleted one can be while its move is
    not known."""

    def stays(path: str, moved_to: str) -> bool:
        ends: Collection[str] = [moved_to] if ov.moves_known else ov.unused
        return any(keeps_rows(path, end, ov.unused) for end in ends)

    return frozenset(
        [
            *(p for p in sent if p not in ov.unused),
            *(p for p, moved_to in deleted.items() if not stays(p, moved_to)),
        ]
    )


async def _read_files(
    scope: tuple[str, str],
    ov: PrOverlay,
    paths: list[str],
    read: Callable[[str], Awaitable[bytes | None]],
    deadline: float,
    hard_end: float | None,
) -> dict[str, _Sent]:
    """The changed files `paths` whose text was read and parsed; `ov.unused` says why the
    index rows of a file stay."""
    sent: dict[str, _Sent] = {}
    for p in paths:
        source = await capped_read(read, p, ov.unused)
        if source is None:
            ov.unused.setdefault(p, NOT_PARSED)
            continue
        digest = _digest(source)
        got = await _file_facts(scope, p, source, digest, deadline, hard_end)
        if got is None:
            ov.unreached += 1
            ov.unused[p] = BUSY
            continue
        facts = got[1]
        sent[p] = _Sent(source, digest, *got)
        if not facts.degraded:
            ov.parsed.append(p)
        if facts.degraded or facts.calls_failed:
            ov.unused[p] = NOT_PARSED
        elif facts.sites is None:
            ov.unused[p] = LANGUAGE
    return sent


async def _bind_files(
    scope: tuple[str, str],
    ov: PrOverlay,
    sent: dict[str, _Sent],
    names: _Names,
    deadline: float,
    hard_end: float | None,
) -> None:
    """Bind each file's calls against `names`; a file whose binding does not end in the
    request's time is `BUSY`."""
    for p, f in sent.items():
        if not (f.facts.symbols or f.facts.sites):
            continue
        own = names.of(f.facts.names)
        key = (p, f.digest, own.digest())
        edges = _FILE_EDGES.get(key)
        if edges is None and (f.pf is not None or key in _BINDING):
            edges = await _bind_parsed(key, f.pf, own, hard_end)
        elif edges is None:
            store = functools.partial(_FILE_EDGES.put, key)
            edges = await _in_turn(
                scope, key, deadline, store, _parsed_edges, p, f.source, own, hard_end=hard_end
            )
        if edges is None:
            ov.unreached += 1
            ov.unused.setdefault(p, BUSY)
            continue
        f.edges = edges
        if edges.failed:
            ov.unused.setdefault(p, NOT_PARSED)
        ov.edges.extend(edges.found)


async def _bind_parsed(
    key: tuple[str, str, str], pf: Any, names: _Names, hard_end: float | None
) -> _Edges | None:
    """`_file_edges` of the tree in hand, which is no parse and takes no turn, or the
    result of the job that already binds `key`, which needs no tree. None when `hard_end`
    passes first; the binding runs on, and the next ask waits for it or finds its result
    kept."""
    task = _BINDING.get(key)
    if task is None:
        context = contextvars.copy_context()
        task = asyncio.get_running_loop().run_in_executor(
            _BIND_POOL, context.run, _file_edges, pf, names
        )
        _BINDING[key] = task

        def finished(t: asyncio.Future[_Edges]) -> None:
            _BINDING.pop(key, None)
            if not t.cancelled():
                _FILE_EDGES.put(key, t.result())

        task.add_done_callback(finished)
    left = None if hard_end is None else max(0.0, hard_end - time.monotonic())
    done, _ = await asyncio.wait({task}, timeout=left)
    return task.result() if done else None


class _IndexRows(NamedTuple):
    """The index's rows of the replaced files, by path."""

    compiler_edges: dict[str, list[dict[str, Any]]]
    parser_edges: dict[str, list[dict[str, Any]]]
    compiler_symbols: dict[str, list[dict[str, Any]]]
    parser_symbols: dict[str, list[dict[str, Any]]]
    lost: dict[str, set[str]]  # the ids of the definitions the change removes


async def _index_rows(
    repo: Any,
    org: str,
    ns: str,
    ov: PrOverlay,
    sent: Mapping[str, _Sent],
    deleted: Mapping[str, str],
) -> tuple[_IndexRows | None, list[str]]:
    """(what the index holds in both tiers of the files `ov` replaces, what that left out for
    the note). None when there is no such file or a read fails: the parsed edges then answer
    alone."""
    # a file that moved comes before the cut: the rows of its old path are its own
    removed = sorted((p for p in deleted if p in ov.replaced), key=lambda p: deleted[p] not in sent)
    paths = [*(p for p in sent if p in ov.replaced), *removed[:DELETED_MAX]]
    left_out: list[str] = []
    if not paths:
        return None, left_out
    if len(removed) > DELETED_MAX:
        left_out.append(f"callers of {len(removed) - DELETED_MAX} deleted file(s) not checked")
    try:
        edges, symbols = repo.live_edges_for_paths, repo.live_symbols_for_paths
        compiler, parser, compiler_defs, parser_defs = await asyncio.gather(
            edges(org, ns, paths, "scip"),
            edges(org, ns, paths, "treesitter"),
            symbols(org, ns, paths, "scip"),
            symbols(org, ns, paths, "treesitter"),
        )
        lost = _lost_definitions(ov, sent, paths, compiler_defs, parser_defs)
        if len(lost) > LOST_MAX:
            left_out.append(f"callers of {len(lost) - LOST_MAX} removed definition(s) not checked")
        lost = lost[:LOST_MAX]
        keys = [(name, symbol_id) for _, name, symbol_id in lost]
        outside = await repo.ids_defined_outside(org, ns, keys, ov.replaced)
    except Exception as e:  # noqa: BLE001 — the changed files' parsed edges still answer
        return None, [*left_out, _index_unread(ov, e)]
    lost_ids: dict[str, set[str]] = {}
    for path, _, symbol_id in lost:
        if symbol_id not in outside:
            lost_ids.setdefault(path, set()).add(symbol_id)
    return _IndexRows(compiler, parser, compiler_defs, parser_defs, lost_ids), left_out


def _index_unread(ov: PrOverlay, e: Exception) -> str:
    logger.info("pr_overlay: index rows of PR %s not merged: %s", ov.pr_number, e)
    degradations.partial("code_index", "overlay_index_rows_unread", e)
    return INDEX_ROWS_UNREAD


def _lost_definitions(
    ov: PrOverlay,
    sent: Mapping[str, _Sent],
    paths: list[str],
    compiler: Mapping[str, list[dict[str, Any]]],
    parser: Mapping[str, list[dict[str, Any]]],
) -> list[tuple[str, str, str]]:
    """(path, qualified name, id) of each indexed definition of `paths` that the change
    removes. While a changed file is unread, only of a name that holds its module: any
    other can be defined in that file now. None of a file for one platform, whose names
    another file can define too."""
    from server.code.domain.extract.lang_python import module_scope

    defined = {norm(s.qualified_name) for f in sent.values() for s in f.facts.symbols}
    unread = _unread_sources(ov)
    return [
        (p, name, symbol_id)
        for p in paths
        if not build_constrained(p, parser[p])
        for name, symbol_id in lost_definitions(parser[p], compiler[p], defined)
        if not unread or name.startswith(f"{module_scope(p)}::")
    ]


def _unread_sources(ov: PrOverlay) -> list[str]:
    """The changed files the overlay knows no definition of, though they can have some."""
    from server.code.app.index.ingest_parse import detect_lang
    from server.code.domain.extract.overlay_sites import lists_calls

    parsed = set(ov.parsed)
    return [p for p in ov.unused if p not in parsed and lists_calls(detect_lang(p, b""))]


def _gone(ov: PrOverlay, index: _IndexRows) -> frozenset[str]:
    """The ids of the definitions the change removes from the files `ov` replaces."""
    return frozenset[str]().union(*(ids for p, ids in index.lost.items() if p in ov.replaced))


async def _merge_index(
    repo: Any,
    org: str,
    ns: str,
    ov: PrOverlay,
    sent: dict[str, _Sent],
    deleted: Mapping[str, str],
    index: _IndexRows | None,
) -> list[str]:
    """Merge the edges of the files `ov` replaces with their `index` rows, those of the old
    path (`deleted`) for a file that moved. Returns what that left out, for the note. Without
    the rows the parsed edges answer alone."""
    changed = {p: f for p, f in sent.items() if p in ov.replaced}
    ov.misses = {p: f.edges.misses for p, f in changed.items() if f.edges.misses}
    if index is None or not ov.replaced:
        return []
    ov.gone = _gone(ov, index)
    # new path -> old path, but not for a file the index already holds where it moved to
    moved = {
        new: old
        for old, new in deleted.items()
        if new in changed
        and old in index.parser_edges
        and not any(rows.get(new) for rows in index[:4])
    }
    guessed = sorted(
        {
            bare(e.to_qualified_name)
            for f in changed.values()
            for e in f.edges.found
            if e.confidence < SURE
        }
    )
    try:
        declined = await _declined_calls(repo, org, ns, guessed, [*changed, *moved.values()])
    except Exception as e:  # noqa: BLE001 — the changed files' parsed edges still answer
        return [_index_unread(ov, e)]
    merged = await asyncio.to_thread(_merged_files, index, declined, changed, moved, ov)
    if failed := changed.keys() - merged.keys():  # they keep their index rows
        for p in failed:
            ov.unused[p] = NOT_PARSED
            sent[p].edges = sent[p].edges._replace(failed=True)
        ov.replaced = _replaced_paths(ov, sent, deleted)
        ov.gone = _gone(ov, index)
    ov.edges = [e for e in ov.edges if e.path not in merged]
    ov.edges.extend(e for m in merged.values() for e in m.edges)
    ov.changes = tuple(
        sorted((c for m in merged.values() for c in m.changes), key=lambda c: (c.path, c.line))
    )
    ov.misses = {p: m.misses for p, m in merged.items() if m.misses}
    # a deleted file past DELETED_MAX, or whose merge raised, stays hidden and its removed
    # calls are not in `changes`, which only a working tree's answer lists
    unlisted = len(ov.replaced - changed.keys() - set(moved.values()) - merged.keys())
    ov.changes_known = not unlisted
    if not unlisted or ov.kind != "working":
        return []
    return [f"calls of {unlisted} deleted file(s) not listed as removed"]


async def _declined_calls(
    repo: Any, org: str, ns: str, names: list[str], paths: list[str]
) -> dict[str, list[CallSite]]:
    out: dict[str, list[CallSite]] = {}
    for i in range(0, len(names), MISS_NAMES):
        for r in await repo.live_call_misses_for_names(
            org, ns, names[i : i + MISS_NAMES], limit=MISS_ROWS, paths=paths
        ):
            out.setdefault(str(r["path"]), []).append(
                CallSite(
                    caller=norm(str(r["from_qualified_name"])),
                    name=str(r["callee_name"]),
                    line=int(r["line"]),
                    text=str(r["call_text"]),
                    disposition=str(r["disposition"]),
                    candidates=int(r["candidates"]),
                )
            )
    return out


def _merged_files(
    index: _IndexRows,
    declined: Mapping[str, list[CallSite]],
    changed: Mapping[str, _Sent],
    moved: Mapping[str, str],
    ov: PrOverlay,
) -> dict[str, FileMerge]:
    """`merge_file` of each replaced file whose index rows were read, but those it raised for.
    One not in `changed` is deleted, so it has no text; one in `moved` has its rows under the
    old path given there."""
    from server.code.app.symbol.edges import _GRAPH_EDGE_KINDS

    out: dict[str, FileMerge] = {}
    old_paths = set(moved.values())
    for p in index.parser_edges:
        if p not in ov.replaced or p in old_paths:  # its calls did not bind: its rows stay
            continue
        f, at = changed.get(p), moved.get(p, p)
        parser = [r for r in index.parser_edges[at] if str(r["edge_kind"]) in _GRAPH_EDGE_KINDS]
        compiler = [r for r in index.compiler_edges[at] if str(r["edge_kind"]) in _GRAPH_EDGE_KINDS]
        defined = index.parser_symbols[at] or index.compiler_symbols[at]
        try:
            out[p] = merge_file(
                p,
                rows=prefer_scip_edges([*compiler, *parser]),
                twins=parser,
                parsed=f.edges.found if f else (),
                conversions=f.edges.conversions if f else (),
                sites=(f.facts.sites or ()) if f else (),
                missed=f.edges.misses if f else (),
                declined=declined.get(at, ()),
                was=[row_definition(r) for r in defined],
                now=[_sent_definition(s) for s in f.facts.symbols] if f else (),
                text=f.facts.text if f else SentText(),
                lost=ov.gone,
                was_path=at,
            )
        except Exception as e:  # noqa: BLE001 — per file, never the overlay
            logger.warning("pr_overlay: %s not merged with its index rows: %r", p, e)
    return out


def row_definition(r: Mapping[str, Any]) -> Definition:
    """The definition a symbol row is of: an index row, or a `SentFile.row`."""
    return Definition(
        name=norm(str(r["qualified_name"])),
        symbol_id=str(r["symbol_id"]),
        kind=str(r["kind"]),
        start=int(r["start_line"]),
        end=int(r["end_line"]),
        embeds=_embeds(str(r["qualified_name"]), str(r["signature"])),
    )


def _sent_definition(s: Any) -> Definition:
    return Definition(
        name=norm(s.qualified_name),
        symbol_id=s.id,
        kind=s.kind,
        start=int(s.start_line),
        end=int(s.end_line),
        embeds=_embeds(s.qualified_name, s.signature),
    )


def _embeds(qualified_name: str, signature: str) -> frozenset[str]:
    """`Definition.embeds` of the Go struct or interface with this name and signature."""
    from server.code.domain.extract.go_implementors import interface_method_names, struct_embeds

    listed = signature.partition(" [go:build")[0]
    written = [*struct_embeds(listed), *interface_method_names(listed)[1]]
    own = qualified_name.rpartition("::")[0]
    return frozenset(
        f"{package or own}::{name}" for package, _, name in (w.rpartition(".") for w in written)
    )


async def capped_read(
    read: Callable[[str], Awaitable[bytes | None]], path: str, unused: dict[str, str]
) -> bytes | None:
    """The post-image of `path`, or None when there is none or it is over
    `code_ingest_max_file_bytes` (0: no cap), which `unused` then says. A mirror read
    raises BlobTooLarge for such a file; a posted one is measured here."""
    from server.code.app.index import gitrepo

    cap = settings.code_ingest_max_file_bytes
    try:
        source = await read(path)
        over = source is not None and bool(cap) and len(source) > cap
    except gitrepo.BlobTooLarge:
        source, over = None, True
    if over:
        unused[path] = TOO_LARGE
        return None
    return source


def _note_left_out(ov: PrOverlay, sent: dict[str, _Sent], unmerged: list[str]) -> None:
    """`ov.note`: what the overlay left out, `unmerged` in its merge with the index. A file
    over the size cap, a parse past its limits or one that raised, and calls the extractor
    could not list, fail the same way for the same content: an overlay with only those is
    cached with this note, and `degraded` does not list them. A file not reached keeps the
    overlay out of the cache (`load_pr_overlay`). A part that starts as one of `_NOT_IN_BRIEF`
    is not in a brief's note (`brief_note`)."""
    from server.code.app.symbol.diff import _parse_unified_diff_full, new_side_paths

    parts = []
    too_large = {p for p, why in ov.unused.items() if why == TOO_LARGE}
    # the files whose added lines a brief would place (`impact._new_side`)
    placed = new_side_paths(_parse_unified_diff_full(ov.diff)[2]) if too_large else []
    oversized = len(too_large.intersection(placed))
    if oversized:
        parts.append(f"{oversized} changed file(s) over code_ingest_max_file_bytes, not parsed")
    unread = _unread_sources(ov)
    past_cap = sum(ov.unused[p] == OVER_CAP for p in unread)
    if past_cap:
        parts.append(
            f"calls of {past_cap} changed file(s) not read: past the first {MAX_FILES} or the"
            " diff's cut"
        )
    no_text = sum(ov.unused[p] == NOT_PARSED and p not in sent for p in unread)
    if no_text:
        parts.append(f"calls of {no_text} changed file(s) not read: sent without their text")
    timed_out = sum(f.facts.timed_out for f in sent.values())
    failed = sum(f.facts.degraded for f in sent.values()) - timed_out
    calls_failed = sum(f.facts.calls_failed or f.edges.failed for f in sent.values())
    if timed_out:
        parts.append(f"{timed_out} changed file(s) whose parse ran past its limits")
    if failed:
        parts.append(f"{failed} changed file(s) whose parse failed")
    if calls_failed:
        parts.append(f"{calls_failed} changed file(s) whose calls could not be extracted")
    if ov.unreached:
        parts.append(
            f"{ov.unreached} changed file(s) {NOT_REACHED}: the request's parse time was spent"
            " or a parse could not run"
        )
    ov.note = "; ".join([*parts, *unmerged])


async def _name_table(
    repo: Any,
    org: str,
    ns: str,
    names: list[str],
    *,
    pr_number: int,
    table_at: tuple[str, int] | None,
) -> NameTable:
    """`CodeRepo.name_candidates` over `names` in chunks (bare name →
    [(symbol_id, qualified_name, kind)], repo-wide, both tiers); a failed
    chunk contributes nothing — the PR's own definitions still bind. Each
    name's answer is kept per `table_at`, so a later review of the same PR
    reads only the names it has not asked about of this name table."""
    names = names[:MAX_NAMES]
    table: NameTable = {}
    missing: list[str] = []
    for n in names:
        hit = _NAMES.get((org, ns, table_at, n)) if table_at else None
        if hit is None:
            missing.append(n)
        elif hit:
            table[n] = list(hit)
    for i in range(0, len(missing), NAME_CHUNK):
        chunk = missing[i : i + NAME_CHUNK]
        try:
            got = await repo.name_candidates(org, ns, chunk)
        except Exception as e:  # noqa: BLE001 — a failed chunk adds nothing; the PR's own names still bind
            logger.info("pr_overlay: name table read failed for PR %s: %s", pr_number, e)
            degradations.partial("code_index", "overlay_names_unread", e)
            continue
        for n in chunk:
            rows = list(got.get(n) or [])
            if rows:
                table.setdefault(n, []).extend(rows)
            if table_at:
                _NAMES.put((org, ns, table_at, n), tuple(rows))
    return table


async def _index_head(repo: Any, org: str, ns: str) -> str | None:
    """The indexed commit the name answers and the overlay are kept under: '' when the
    namespace indexes nothing (the names are read, not kept), None when the head does not
    read (nothing is kept)."""
    try:
        return str(await repo.get_state(org, ns, "git_head") or "")
    except Exception:  # noqa: BLE001 — unknown head: read the names, keep nothing
        return None


async def _state_generation(repo: Any, org: str, ns: str) -> int | None:
    """The namespace's state generation (`CodeRepo.state_generation`), read before the
    name table so the answers kept under it are at least that new; None when it does not
    read (nothing is kept)."""
    try:
        return int(await repo.state_generation(org, ns))
    except Exception:  # noqa: BLE001 — unknown generation: read the names, keep nothing
        return None


def _table_at(index_head: str | None, generation: int | None) -> tuple[str, int] | None:
    """The name table the answers are kept under: the indexed commit and the state
    generation. None when the namespace indexes nothing or either did not read."""
    return (index_head, generation) if index_head and generation is not None else None


async def overlay_for_namespace(repo: Any, org: str, ns: str, pr_number: int) -> PrOverlay:
    """The overlay through the namespace's repo entry (mirror, branch,
    indexed prefixes): the request's working tree or posted post-image when it sent
    one, else the mirror's. A working tree of another repository raises
    WrongRepositoryError. `no_repo_entry` when the namespace has none, `no_git_mirror: …`
    (`mirrors.history_dir`) on a host without the mirror the caller sent nothing to."""
    from server.code.domain.index.repos import repo_for_namespace

    img = sent_image(org, ns, pr_number)
    cfg = repo_for_namespace(org, ns)
    if cfg is None:
        return PrOverlay(pr_number=int(pr_number), reason=NO_REPO)
    if img is not None:
        return await load_posted_overlay(repo, org, ns, img, path_prefixes=tuple(cfg.path_prefixes))
    from server.code.app.index.mirrors import history_dir

    git_dir, gap = await history_dir(cfg)
    if gap:
        return PrOverlay(pr_number=int(pr_number), reason=gap)
    return await load_pr_overlay(
        repo,
        org,
        ns,
        git_dir=git_dir,
        pr_number=pr_number,
        branch=cfg.git_branch,
        path_prefixes=tuple(cfg.path_prefixes),
    )


class PrTips(NamedTuple):
    """An open PR's head on the mirror and its merge base with the indexed branch's tip:
    the range `load_pr_overlay` reads."""

    head_sha: str
    base_sha: str  # '' when the mirror lacks the branch or the histories are unrelated


async def open_pr_tips(cfg: Any, pr_number: int) -> PrTips | None:
    """`PrTips` of PR `pr_number` from the namespace's mirror as it stands: two git reads,
    no clone, fetch or overlay build, so a caller can key a result on the PR's range
    before it loads the overlay. None without a mirror here, without the PR's head ref,
    or when git fails: the overlay's own load answers then."""
    from server.code.app.index import gitrepo
    from server.code.app.index.mirrors import history_dir

    git_dir, gap = await history_dir(cfg, clone=False)
    if gap:
        return None
    pull, branch = gitrepo.pull_head_ref(pr_number), f"refs/heads/{cfg.git_branch}"
    try:
        tips = await gitrepo.ref_tips(git_dir, pull, branch)
        head, tip = tips.get(pull, ""), tips.get(branch, "")
        base = await gitrepo.merge_base(git_dir, head, tip) if head and tip else ""
    except gitrepo.GitError as e:
        logger.info("pr_overlay: tips of PR %s not read: %s", pr_number, e)
        return None
    return PrTips(head, base) if head else None


__all__ = [
    "HEAD_MOVED",
    "HEAD_NOT_IN_MIRROR",
    "INDEX_ROWS_UNREAD",
    "LOAD_FAILED",
    "NO_GIT_MIRROR",
    "NO_MERGE_BASE",
    "NOT_REACHED",
    "NO_REPO",
    "OVERLAY_TIER",
    "Merged",
    "OverlayEdge",
    "OverlaySymbol",
    "PostImage",
    "PrOverlay",
    "PrTips",
    "apply_overlay",
    "capped_read",
    "classify_symbols",
    "cut_diff",
    "deleted_paths",
    "diff_paths",
    "has_working",
    "indexed_deletions",
    "keeps_rows",
    "load_posted_overlay",
    "load_pr_overlay",
    "merge_name_table",
    "new_side_hunks",
    "open_pr_tips",
    "overlay_for_namespace",
    "overlay_off",
    "parsable_paths",
    "parse_symbols",
    "post_image_of",
    "posted",
    "reads_post_image",
    "reset_cache_for_tests",
    "sent_image",
    "symbols_named",
    "working_disclosure",
    "working_image",
]
