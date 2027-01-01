"""SCIP delta wire format (versioned) + application to the scip tier.

The producer (CI job or scripts/scip_harness) converts scip-clang protobuf
output into THIS normalized JSON shape — the server never parses protobuf.
Uploaded chunked via code.scip_ingest, assembled and applied by the
code_scip_apply worker. Symbol ids come from the SAME shared hash
(server/code/domain/extract/treesitter.symbol_id) the fast tier uses.

Apply semantics per touched file: upsert every symbol/edge the delta
emits for it, tombstone scip rows in that file the delta no longer emits;
files in `deleted_files` tombstone entirely. A file in `skipped_files` (its
document failed to convert) keeps its rows and is marked stale. Idempotent —
re-applying the same delta converges to the same live set.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import sys
import time
from collections.abc import Callable, Collection, Generator, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, Protocol, Self

from pydantic import BaseModel, Field, model_validator

from server.code.app.index.entry_lock import (
    OrderUnread,
    check_held,
    claim_tier_rows,
    give_pass_apply_up,
    name_pass_apply,
    pass_move_detail,
)
from server.code.domain.extract.treesitter import symbol_id
from server.code.domain.index.compiler_tiers import (
    CLOCK_MARGIN,
    INDEXED_AT_TIERS,
    SUFFIXES,
    TIERS,
    build_input,
    build_input_specs,
    owns_path,
    same_commit,
)
from server.code.domain.index.state import (
    MARKS_PAGE,
    REVISION_MARK,
    SCIP_DROPPED_PREFIX,
    SCIP_STALE_PREFIX,
    WINDOW_MARK,
)
from server.code.store.index import CodeRepo, build_row, versions_past
from server.code.store.index.symbols import LastRow
from server.core.ch import own_write_reads
from server.core.ch_params import chunks
from server.core.errors import caller_text
from server.core.listed_names import quoted_scope
from server.core.numbers import float32
from server.workers import pass_context

logger = logging.getLogger(__name__)

# a tier's watermark key, by the tier `apply_delta` names
_WATERMARKS = {t.producer: t.watermark_key for t in TIERS}
# a full commit id, as the mirror's reads take one (`gitrepo.missing_commits`)
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


DELTA_VERSION = 1
# The delta versions this build applies from a harness's delta file, which the worker
# or CLI reading it applies as its own tier. A version-2 delta lists skipped files,
# whose stale marks a build that applies version 1 only does not write, so that build
# refuses it.
DELTA_VERSIONS = (1, 2)
# An upload's versions add the JVM tier's (`scip_commit_jvm`, skipped files or not): a
# build that applies versions 1 and 2 only would apply it as the C++ tier's
# (`watermark_key_for` reads an unknown producer as scip-clang), so it refuses it. Only
# an upload, whose producer names its tier, carries it.
UPLOAD_DELTA_VERSIONS = (*DELTA_VERSIONS, 3)
# not a setting: the last second a ClickHouse DateTime holds (2106-02-07 06:28:15 UTC).
INDEXED_AT_MAX = 2**32 - 1


class ScipSymbol(BaseModel):
    qualified_name: str
    name: str = ""
    kind: str = "function"
    signature: str = ""
    line_start: int = 0
    line_end: int = 0
    doc: str = ""
    scip_symbol: str = ""
    decl_paths: list[str] = Field(default_factory=list)


_ByteOffset = Annotated[int, Field(strict=True, ge=0, le=0xFFFFFFFF)]


class ScipEdge(BaseModel):
    edge_kind: Literal["calls", "includes", "inherits", "overrides", "uses_type"] = "calls"
    from_qualified_name: str
    from_signature: str = ""
    to_qualified_name: str
    to_signature: str = ""
    line: int = 0
    # Compiler edges are exact (1.0). The one graded shape is a constructor reached
    # through a factory (`std::make_shared<T>`) on a class with several constructors:
    # the type is exact, the overload is not, so the converter emits one edge per
    # overload at 0.8. Absent from the wire when 1.0.
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    site_ranges: list[tuple[_ByteOffset, _ByteOffset]] = Field(default_factory=list, fail_fast=True)

    @model_validator(mode="after")
    def _ordered_calls(self) -> Self:
        if self.site_ranges and (self.edge_kind != "calls" or self.line < 1):
            raise ValueError("an invocation needs a call edge and a source line")
        previous = None
        for span in self.site_ranges:
            if span[0] >= span[1] or (previous is not None and span <= previous):
                raise ValueError("expected distinct ordered nonempty invocation ranges")
            previous = span
        return self


class ScipFile(BaseModel):
    path: str
    deleted: bool = False
    symbols: list[ScipSymbol] = Field(default_factory=list)
    edges: list[ScipEdge] = Field(default_factory=list)
    # TypeScript references to a term whose definition the converted index does not hold
    # (a member the pass did not index): the converter cannot tell an arrow-function const
    # from a plain one, so it lists the edge it would write for a function apart from
    # `edges`. The apply moves one into `edges` when the stored compiler-tier row of its
    # target is a function. A build that does not know the list ignores it and writes no
    # such edge. Absent from the wire when empty.
    held_edges: list[ScipEdge] = Field(default_factory=list)


# Producer capabilities a delta may declare. `ctor_calls`: a FULL index converted with
# its source, so every file's constructor calls through factories are in the delta; a
# `clang`-tier apply records it in code_index_state (`scip_ctor_calls`) and the read side
# stops labelling a constructor's empty answer `ctor_edges_absent` for scip-covered seeds.
# `full`: a C++ index converted whole. Such a delta speaks for the namespace's
# constructor calls whether it claims them or not: without `ctor_calls` its `clang`-tier
# apply records "0", which withdraws an earlier claim.
FEATURE_CTOR_CALLS = "ctor_calls"
FEATURE_FULL = "full"
STATE_SCIP_CTOR_CALLS = "scip_ctor_calls"


class ScipDelta(BaseModel):
    """A delta held whole: an upload's (`code.scip_ingest`). A harness's delta file is
    read a round at a time (`delta_file.DeltaFile`); `apply_delta` takes either through
    `_Delta`."""

    delta_version: int = DELTA_VERSION
    # a commit is a sha (40 or 64 hex); the header stays small for the whole apply
    commit: str = Field(max_length=64)
    # Unix seconds when the fast tier reached `commit`, on the clock of the server
    # process that wrote the fast tier's rows, the one that also stamps
    # `code_files.created_at` (the JVM harness reads it with git_head); 0 for none.
    # The apply writes it as the watermark's time: a fast-tier file rewritten for a
    # later commit while the build ran reads as stale against it (`scip_stale_paths`).
    # Bounded by the DateTime column that holds it, so a value it cannot hold fails
    # the parse, before a row.
    indexed_at: int = Field(default=0, ge=0, le=INDEXED_AT_MAX)
    base: str = Field(default="", max_length=64)
    files: list[ScipFile] = Field(default_factory=list)
    deleted_files: list[str] = Field(default_factory=list)
    # documents the converter skipped: their rows stay, marked stale
    skipped_files: list[str] = Field(default_factory=list)
    features: list[Annotated[str, Field(max_length=64)]] = Field(
        default_factory=list, max_length=16
    )

    def rounds(self, max_files: int, keep: Callable[[str], bool]) -> Generator[list[ScipFile]]:
        """Its kept files, then its deleted paths, `max_files` a round."""
        todo = [f for f in self.files if keep(f.path)]
        todo += [ScipFile(path=path, deleted=True) for path in self.deleted_files]
        for start in range(0, len(todo), max_files):
            yield todo[start : start + max_files]


class _Delta(Protocol):
    """What the apply reads of a delta: `ScipDelta` or `delta_file.DeltaFile`."""

    commit: str
    deleted_files: list[str]
    skipped_files: list[str]
    features: list[str]

    def rounds(self, max_files: int, keep: Callable[[str], bool]) -> Generator[list[ScipFile]]: ...


class ScipApplyStats(BaseModel):
    files: int = 0
    symbols_new: int = 0
    symbols_tombstoned: int = 0
    ctor_calls_recorded: bool = False
    ctor_calls_withdrawn: bool = False
    edges_new: int = 0
    edges_tombstoned: int = 0
    edges_dropped_declarations: int = 0
    edges_dropped_unresolved: int = 0  # held on the target's kind, which is not a function
    files_skipped_out_of_scope: int = 0
    files_skipped_excluded: int = 0  # the entry's path denylist
    files_skipped_other_tier: int = 0  # a file another compiler tier owns (`owns_path`)
    files_skipped_later: int = 0  # a late delta's file a later build wrote (`_written_past`)


def _path_refusal(org: str, ns: str) -> Any:
    """`path -> reason` from the entry's path-level denylist; an unknown namespace
    refuses nothing."""
    try:
        from server.code.app.index.denylist import denylist_for
        from server.code.domain.index.repos import repo_for_namespace

        cfg = repo_for_namespace(org, ns)
        if cfg is None:
            return lambda _p: ""
        rules = denylist_for(cfg)
        return rules.reason
    except Exception:  # noqa: BLE001 — unknown namespace: apply unfiltered
        return lambda _p: ""


def _indexable_prefixes(org: str, ns: str) -> tuple[str, ...]:
    try:
        from server.code.domain.index.repos import repo_for_namespace

        cfg = repo_for_namespace(org, ns)
        return tuple(cfg.path_prefixes) if cfg else ()
    except Exception:  # noqa: BLE001 — unknown namespace: apply unfiltered
        return ()


async def _declaration_line_test(
    repo: CodeRepo, org: str, ns: str, path: str
) -> Callable[[int], bool] | None:
    """Without source or enclosing ranges, conversion can assign a method
    declaration to the preceding inline function. Check the stored class
    and function spans before accepting that call. Keep all edges when
    the parser has no coverage of this file."""
    try:
        spans = await repo.chunk_spans_for_path(org, ns, path)
    except Exception:  # noqa: BLE001 — validation is best-effort
        return None
    fn_symbol_spans: list[tuple[int, int]] = []
    try:
        fn_symbol_spans = _function_symbol_spans(
            await repo.live_symbols_for_path(org, ns, path, "treesitter")
        )
    except Exception:  # noqa: BLE001 — validation is best-effort
        pass
    return _declaration_line_test_from_spans(spans, fn_symbol_spans)


def _function_symbol_spans(rows: list[dict[str, Any]]) -> list[tuple[int, int]]:
    """The (start, end) spans of the parser tier's function symbols among `rows`: a
    function SYMBOL's span is a body too. The chunker files a component declared through
    a wrapper (`const Grid = forwardRef((…) => …)`) as skeleton windows, and
    the chunk test alone would call every call inside it a "declaration"."""
    return [
        (int(r.get("start_line") or 0), int(r.get("end_line") or 0))
        for r in rows
        if str(r.get("kind") or "") in ("function", "method")
    ]


def _declaration_line_test_from_spans(
    spans: list[tuple[str, int, int]],
    fn_symbol_spans: list[tuple[int, int]] = (),  # type: ignore[assignment]
) -> Callable[[int], bool] | None:
    """`_declaration_line_test` over spans already read (a round's), plus the parser
    tier's function-symbol spans."""
    if not spans:
        return None
    fn_spans = [(s, e) for k, s, e in spans if k == "function"] + list(fn_symbol_spans)
    skel_spans = [(s, e) for k, s, e in spans if k == "class_skeleton"]
    if not skel_spans:
        return None

    def _test(line: int) -> bool:
        if any(s <= line <= e for s, e in fn_spans):
            return False
        return any(s <= line <= e for s, e in skel_spans)

    return _test


APPLY_ROUND_FILES = 100
"""Files per round of `apply_delta`: the live symbols, edges and chunk spans
of a round are read in one statement per table (the repository batches 100
paths a statement) and the round's rows land in one insert per table.
Walking files one at a time costs three reads and two inserts a file, each
insert waiting under async committed inserts (a lone writer waits the busy
timeout for company); per round the same rows take a few statements a
hundred files."""


class _RoundSink:
    """The rows a round collects for its one insert per table."""

    def __init__(self) -> None:
        self.symbols: list[dict[str, Any]] = []
        self.edges: list[dict[str, Any]] = []


def _has_round_reads(repo: Any) -> bool:
    """The repository (or a stand-in that says so) serves the round reads.
    Attribute presence is not the test: a mock answers every name."""
    return isinstance(repo, CodeRepo) or getattr(repo, "supports_round_reads", False) is True


async def apply_delta(
    repo: CodeRepo,
    org: str,
    ns: str,
    delta: _Delta,
    *,
    tier: str,
    leased: Callable[[], AbstractAsyncContextManager[Any]] = contextlib.nullcontext,
    late: str = "",
    late_base: str = "",
) -> ScipApplyStats:
    """Apply `delta` a round of files at a time, each round read off the event loop; its
    deleted paths go last. A `late` delta, an uploaded batch whose commit `late` follows,
    the commit its tier's watermark holds or kept (`watermark_past`), leaves each file a
    later build up to `late` wrote, its rows and marks (`_written_past`), and marks it
    stale at its commit: its move takes the watermark back to its commit, which vouches for
    none of that build's rows. The mark ends when a delta of the tier applies the file, as
    the next build from there does for a file its window lists. It also marks each file it
    writes that no later build wrote whose bytes, or a build input that can reach it, the
    window from its commit to `late` changed (`_late_unbuilt`, `mark_window_unbuilt`): the
    later build, which did not list the file, vouched for its own rows of it, and the move
    back would vouch for these, but where that build ran from its commit (`late_base`, the
    base its move recorded). `tier` is the compiler tier the delta comes from: its
    skipped files are marked stale under it, and so is each file it applies whose row
    nothing here ties to the delta's commit (`_mark_stale`, `uncovered_of`), but for a tier
    dated by indexed_at (`INDEXED_AT_TIERS`). A native pass's first apply claims the tier's
    rows of the entry first, and applies nothing when a batch moved the tier's watermark
    while the pass built (`claim_tier_rows`), and names its apply under the tier's
    `applying_key` before its first row, which its move gives up (`name_pass_apply`). Each
    write phase (a round, the stale marks, each constructor-call record) runs in
    `leased()`: a caller that holds a job renews it there and bounds the phase's inserts by
    the renewed lease."""
    await claim_tier_rows(repo, org, ns)
    await name_pass_apply(repo, org, ns, delta.commit)
    stats = ScipApplyStats()
    # The tier's own files only, documents, deletions and skips alike: another tier's
    # watermark vouches for the rest, and its runs alone write or retire their rows
    # (`owns_path`), as an upload whose producer names no tier applies for the C++ one.
    skipped_paths = {p for p in delta.skipped_files if owns_path(tier, p)}
    stats.files_skipped_other_tier += len(set(delta.skipped_files) - skipped_paths)
    prefixes = _indexable_prefixes(org, ns)
    refused = _path_refusal(org, ns)

    def out_of_scope(path: str) -> bool:
        return bool(prefixes) and not any(path.startswith(p) for p in prefixes)

    def keep(path: str) -> bool:
        # Server-side scope enforcement: a full scip index sweeps the whole compile
        # graph (contrib/, build/, system headers). Only the repo's configured
        # prefixes belong in the index.
        if out_of_scope(path):
            stats.files_skipped_out_of_scope += 1
            return False
        # The entry's path denylist (exclude globs, the built-in rules) binds the
        # compiler tier too — a path the parser tier refuses must not enter through a
        # scip index. The content rule (generated headers) is the producer's
        # (`scip_to_delta.py --exclude-generated`): the delta carries no source.
        if refused(path):
            stats.files_skipped_excluded += 1
            return False
        if not owns_path(tier, path):
            stats.files_skipped_other_tier += 1
            return False
        # Two documents of one path, one failed: this entry lacks what the failed one
        # defined, so a key diff against it would tombstone those rows. They stay.
        return path not in skipped_paths

    cxx = tier == "clang"  # only scip-clang's converter speaks for constructor calls
    claims = cxx and FEATURE_CTOR_CALLS in delta.features
    if cxx and FEATURE_FULL in delta.features and not claims:
        # A full run that withholds the claim, for any reason, withdraws it. No source, or a
        # document the scan missed outside its files, leaves no stale mark to stand in; a
        # skipped document leaves marks, but the claim waits, as the converter's does, for a
        # full run that skips none. Before the rounds, as a claim is recorded after them: a
        # run without the claim that stops partway leaves no claim over what it wrote.
        async with leased():
            await _record_ctor_calls(repo, org, ns, delta.commit, "0")
        stats.ctor_calls_withdrawn = True
    rounds = delta.rounds(APPLY_ROUND_FILES, keep)
    refreshed, applied, marked, restored, left, dropped, wrote = await _apply_rounds(
        repo,
        org,
        ns,
        tier,
        delta,
        rounds,
        skipped_paths,
        stats,
        leased,
        late=late,
    )
    if stats.files_skipped_other_tier:
        logger.warning(
            "compiler tier: %s: the %s delta of %s holds %d file(s) another tier owns, left out",
            ns,
            tier,
            delta.commit[:12],
            stats.files_skipped_other_tier,
        )
    # a skipped file the entry would not keep is never marked, and a marked one it no
    # longer keeps (its paths narrowed, an exclude added) is emptied: no apply of the
    # file would come to clear it
    skipped = {p for p in skipped_paths if not out_of_scope(p) and not refused(p)}
    skipped |= left
    refreshed |= {p for p in marked if out_of_scope(p) or refused(p)}
    unbuilt = None
    if late:
        unbuilt = await _late_unbuilt(
            repo, org, ns, tier, delta.commit, late, wrote, later_base=late_base
        )
    async with leased():
        await end_window_marks(repo, org, ns, tier, delta)
        await _mark_stale(
            repo,
            org,
            ns,
            tier,
            delta.commit,
            skipped,
            refreshed,
            marked,
            applied,
            restored=restored,
            late=bool(late),
            dropped=dropped,
        )
        if unbuilt is not None:  # after `_mark_stale`, which empties those of what it applied
            await mark_window_unbuilt(repo, org, ns, tier, unbuilt)
    if claims:
        async with leased():
            await _record_ctor_calls(repo, org, ns, delta.commit, "1")
        stats.ctor_calls_recorded = True
    return stats


async def _restored(
    repo: CodeRepo, org: str, ns: str, tier: str, commit: str, deleted: set[str]
) -> set[str]:
    """Of the files a round deletes (`deleted`), each holding a compiler row or a mark of
    the tier, those whose live fast-tier row holds bytes a build at `commit` did not
    compile (`_untied`), by the entry's mirror here: a later commit restored the file, and
    the batch of the commit that deleted it applies after that commit's build. Their
    compiler rows stay, marked as those of a file the build did not compile
    (`_mark_stale`): retired, the file would read current with none, and no later mark
    could find it (`mark_uncovered` marks a file with rows). Empty for a tier dated by
    indexed_at, and where no mirror here holds `commit`: the deletion retires the rows.
    `OrderUnread` where a read of the mirror fails, its probe for `commit` or the read of
    the rows' commits or blobs in it (`_untied`), before any row of the round is retired:
    the apply waits for a read that works."""
    if not deleted or tier in INDEXED_AT_TIERS:
        return set()
    try:
        git_dir = await _mirror_here(org, ns, commit)
    except _unread_mirror() as e:
        raise OrderUnread(f"no mirror read for {commit[:12]}: {caller_text(e)}") from e
    if not git_dir:
        return set()
    with own_write_reads():
        revisions = await repo.file_revisions(org, ns, sorted(deleted))
    if (untied := await _untied(git_dir, commit, revisions)) is None:
        raise OrderUnread(f"no read of the restored files' rows at {commit[:12]}")
    return untied


async def _written_past(
    repo: CodeRepo, org: str, ns: str, tier: str, commit: str, files: list[ScipFile], later: str
) -> set[str]:
    """Of the paths of `files`, those a build wrote at a commit after `commit` and up to
    `later`, which follows it (`watermark_past`), by the entry's mirror: a later build,
    whose rows a late delta of `commit` leaves (`apply_delta`'s `late`). A build wrote a
    path when the newest version of one of its compiler rows is the build's
    (`scip_row_commits`): a retirement, as one that only retired an edge leaves no live
    row of its commit, and the row a build that found the file's rows unchanged, but for
    symbols it retired, writes again (`_apply_file`) count. It also wrote it when the
    newest version of the key of a symbol the path's document holds is the build's, at any
    path (`scip_key_commits`): the key holds no path, so a build that moved the symbol to
    another file wrote the row the document would replace. A row of a commit `later` does
    not contain, as a retirement at a commit a push rewrote away, is no build the
    watermark stood for. A build that
    deleted the path, or compiled it to a document with no symbol or edge (`_rowless`),
    wrote it too (`SCIP_DROPPED_PREFIX`), as one whose config stopped naming the file
    does, though its last row moved to another file. Raises where no mirror here holds
    `commit`, which `watermark_past` read: the batch fails, its files marked;
    `OrderUnread` where a read of the mirror fails, and the batch waits."""
    if not files:
        return set()
    holders: dict[tuple[str, str], set[str]] = {}
    for f in files:
        for sym in [] if f.deleted else f.symbols:
            key = (sym.qualified_name, symbol_id(sym.qualified_name, sym.signature))
            holders.setdefault(key, set()).add(f.path)
    paths = sorted({f.path for f in files})
    with own_write_reads():
        at = await repo.scip_row_commits(org, ns, paths)
        keyed = await repo.scip_key_commits(org, ns, list(holders)) if holders else {}
    for key, written in keyed.items():
        for path in holders[key]:
            at.setdefault(path, set()).add(written)
    for path, written in (await _dropped_at(repo, org, ns, tier, paths)).items():
        at.setdefault(path, set()).add(written)
    others = {c for commits in at.values() for c in commits if c and c != commit}
    if not others:
        return set()
    try:
        git_dir = await _mirror_here(org, ns, commit)
        if git_dir:
            beyond = await _built_past(git_dir, others, commit, later)
    except _unread_mirror() as e:
        raise OrderUnread(
            f"no read of the rows' commits past {commit[:12]}: {caller_text(e)}"
        ) from e
    if not git_dir:
        raise RuntimeError(f"no mirror here holds {commit[:12]}, which the watermark follows")
    return {p for p, commits in at.items() if commits & beyond}


async def _built_past(git_dir: str, commits: set[str], commit: str, later: str) -> set[str]:
    """Those of `commits`, as the rows spell them, that follow `commit` up to `later`, by
    the mirror: an abbreviated one is the commit it names there (`gitrepo.spelled_out`)."""
    from server.code.app.index import gitrepo

    ids = await gitrepo.spelled_out(git_dir, commits)
    beyond = await gitrepo.not_contained(git_dir, {i for i in ids.values() if i}, commit)
    beyond -= await gitrepo.not_contained(git_dir, beyond, later)
    return {c for c in commits if ids[c] in beyond}


async def _dropped_at(
    repo: CodeRepo, org: str, ns: str, tier: str, paths: Collection[str]
) -> dict[str, str]:
    """Path -> the commit of the build that last deleted it, or compiled it to a document
    with no symbol or edge (`_rowless`, `SCIP_DROPPED_PREFIX`), for each of `paths` one
    did, in lists that each fit one HTTP form field (`chunks`)."""
    keys = {f"{SCIP_DROPPED_PREFIX}{tier}:{p}": p for p in sorted(paths)}
    found: dict[str, str] = {}
    with own_write_reads():
        for part in chunks(list(keys)):
            found |= await repo.get_states(org, ns, part)
    return {keys[k]: c for k, c in found.items() if c}


async def _dropped_past(
    repo: CodeRepo, org: str, ns: str, tier: str, commit: str, paths: set[str], later: str
) -> set[str]:
    """Of `paths`, those a build of a commit after `commit` and up to `later` deleted, or
    compiled to an empty document (`_dropped_at`), by the entry's mirror; one whose record
    is of an older build is not among them.
    `OrderUnread` where a read of the mirror fails."""
    if not (at := await _dropped_at(repo, org, ns, tier, paths)):
        return set()
    try:
        if not (git_dir := await _mirror_here(org, ns, commit)):
            return set(at)  # unordered, the later build's record stays
        beyond = await _built_past(git_dir, set(at.values()), commit, later)
    except _unread_mirror() as e:
        raise OrderUnread(f"no read of the drops past {commit[:12]}: {caller_text(e)}") from e
    return {p for p, c in at.items() if c in beyond}


async def _apply_rounds(
    repo: CodeRepo,
    org: str,
    ns: str,
    tier: str,
    delta: _Delta,
    rounds: Generator[list[ScipFile]],
    skipped_paths: set[str],
    stats: ScipApplyStats,
    leased: Callable[[], AbstractAsyncContextManager[Any]],
    *,
    late: str,
) -> tuple[set[str], set[str], set[str], set[str], set[str], set[str], set[str]]:
    """Apply `rounds`, each read off the event loop and written in `leased()`: the paths
    the rounds refreshed, those they applied, the tier's marks read before them, the
    deleted files whose rows they kept (`_restored`), those a `late` delta's rounds left
    first, as a later build wrote them (`_written_past`), the files they deleted or
    compiled to an empty document to record (`_rowless`, `SCIP_DROPPED_PREFIX`), those
    with no row to retire among them, for a late delta those no later build recorded, and
    the files whose rows they wrote, for a late delta those no later build wrote
    (`_late_unbuilt`)."""
    reading = False
    refreshed: set[str] = set()
    applied: set[str] = set()
    restored: set[str] = set()
    left: set[str] = set()
    dropped: set[str] = set()
    wrote: set[str] = set()
    try:
        # The tier's marks, read before the rounds: `_mark_stale` empties those of the files
        # this delta applied. A read that fails here aborts the apply with the rounds' file
        # released. The batch before this one in the pass may have just written them
        # (`scip_apply._mark_unlisted`): a read that missed them would leave them in force.
        with own_write_reads():
            marked = await repo.scip_stale_marks(org, ns, tier)
            # A symbol's key holds no path: its row at a file of a later round, or of an
            # earlier one, may be of a host whose clock runs ahead of this one's.
            newest = await repo.scip_newest_symbol(org, ns) if _has_round_reads(repo) else 0
        while True:
            reading = True
            batch = await asyncio.to_thread(next, rounds, None)
            reading = False
            if batch is None:
                break
            # a skipped path keeps its rows, deleted or not (the full run's rule), as does
            # another tier's file
            batch = [
                f
                for f in batch
                if not (f.deleted and (f.path in skipped_paths or not owns_path(tier, f.path)))
            ]
            batch, unrowed = await _with_rows_to_retire(repo, org, ns, batch, marked)
            if late and unrowed:
                # a later build's record stands: written at this older commit it would read
                # as the newest, and a late delta of a commit between would write the file
                unrowed -= await _dropped_past(repo, org, ns, tier, delta.commit, unrowed, late)
            dropped |= unrowed
            agreed: set[str] = set()
            if late and (
                newer := await _written_past(repo, org, ns, tier, delta.commit, batch, late)
            ):
                written = [f for f in batch if f.path in newer]
                agreed = await _agreeing(repo, org, ns, delta.commit, written, stats)
                newer -= agreed
                stats.files_skipped_later += len(newer)
                left |= newer
                batch = [f for f in batch if f.path not in newer]
            gone = {f.path for f in batch if f.deleted}
            if kept := await _restored(repo, org, ns, tier, delta.commit, gone):
                restored |= kept
                batch = [f for f in batch if not (f.deleted and f.path in kept)]
            if not batch:
                continue
            refreshed.update(f.path for f in batch)
            applied.update(f.path for f in batch if not f.deleted)
            # A late delta writes no row of a file it agrees on: the later build's stay the
            # newest, and an older late delta reads the file as that build's
            # (`_written_past`). It is not read again: an answer that changed since would
            # write this commit's row over the later build's.
            if fresh := [f for f in batch if f.path not in agreed]:
                async with leased():
                    newest = await _apply_files(
                        repo, org, ns, delta.commit, fresh, stats, newest=newest
                    )
                wrote.update(f.path for f in fresh if not f.deleted)
                # no later build wrote these (`_written_past`), so none recorded them
                dropped |= _rowless(fresh)
            del batch, fresh  # freed before the next round is read
    finally:
        # a failed apply releases the read's file now; a read cancelled while it runs in
        # its thread keeps it until that read returns and the rounds are collected
        if not reading:
            rounds.close()
    return refreshed, applied, marked, restored, left, dropped, wrote


async def _record_ctor_calls(repo: Any, org: str, ns: str, commit: str, value: str) -> None:
    """`scip_ctor_calls` at `commit`: "1" records the claim, "0" withdraws it."""
    check_held()
    await repo.set_state(
        org,
        ns,
        STATE_SCIP_CTOR_CALLS,
        value,
        detail=json.dumps({"commit": commit, "at": int(time.time())}),
    )


async def _gone_at(org: str, ns: str, commit: str, paths: set[str]) -> set[str]:
    """The marked `paths` with no file at `commit` in the entry's mirror. Empty when the
    mirror cannot say (no entry, no mirror, a commit it lacks, a failed or short read),
    so a failed read keeps every mark. A path holding a line break, which `cat-file`
    cannot take, is asked of the tree, and the tree answers its blobs only: a path holding
    a gitlink is not a source file, and a mark kept there outlives every read that could
    answer it. The tree's names decode with `replace`, so such a path also reads as
    present while the tree holds a name that is not UTF-8 and decodes to it."""
    if not paths or not commit:
        return set()
    try:
        from server.code.app.index import gitrepo
        from server.code.domain.index.repos import repo_for_namespace

        cfg = repo_for_namespace(org, ns)
        if cfg is None or not cfg.git_dir or not await gitrepo.has_commit(cfg.git_dir, commit):
            return set()
        asked = {p for p in paths if "\n" not in p and "\r" not in p}
        gone = asked - await gitrepo.blob_paths_at(cfg.git_dir, commit, asked)
        if unasked := set(paths) - asked:
            gone |= unasked - set(await gitrepo.ls_tree(cfg.git_dir, commit))
        return gone
    except Exception:  # noqa: BLE001 — a failed read can only keep a mark
        return set()


async def _mirror_for(org: str, ns: str, commit: str) -> str | None:
    """The entry's mirror on this host when it holds `commit`; '' (logged) when the
    deployment mirrors the entry and this host cannot read `commit` in it: no mirror
    here, one without the commit, or one git cannot read; None when no configured entry
    holds the namespace, or one another Loom instance indexes (`externally_indexed`),
    so no host here mirrors it."""
    try:
        git_dir = await _mirror_here(org, ns, commit)
    except Exception as e:  # noqa: BLE001 — a check that cannot read the mirror marks
        logger.warning("compiler tier: %s: no mirror read for %s: %s", ns, commit[:12], e)
        return ""
    if git_dir == "":
        logger.info("compiler tier: %s: no mirror here holds %s", ns, commit[:12])
    return git_dir


def _unread_mirror() -> tuple[type[Exception], ...]:
    """The errors of a read of the entry's mirror a later pass may not meet, on which a
    batch waits (`OrderUnread`): git's, its timeouts included, the OS's, and an entry
    registry not read yet (`RegistryUnread`). Any other fails the batch."""
    from server.code.app.index.gitrepo import GitError
    from server.code.domain.index.repos import RegistryUnread

    return (GitError, OSError, RegistryUnread)


async def _mirror_here(org: str, ns: str, commit: str) -> str | None:
    """`_mirror_for`'s answer, unlogged, but a mirror git cannot read raises."""
    from server.code.app.index import gitrepo

    if not (git_dir := await _mirror_dir(org, ns)):
        return git_dir
    return git_dir if await gitrepo.has_commit(git_dir, commit) else ""


async def _mirror_dir(org: str, ns: str) -> str | None:
    """The entry's mirror on this host, whatever it holds; '' where there is none here,
    and None where no host here mirrors the entry (`_mirror_for`)."""
    from server.code.domain.index.repos import externally_indexed, repo_for_namespace

    cfg = repo_for_namespace(org, ns)
    if cfg is None or externally_indexed(cfg) or not cfg.git_dir:
        return None
    return cfg.git_dir if await asyncio.to_thread(Path(cfg.git_dir).is_dir) else ""


async def _commits_here(org: str, ns: str, *commits: str) -> tuple[str | None, list[str]]:
    """The entry's mirror on this host (`_mirror_dir`), and each of `commits` by its full
    id there (`gitrepo.spelled_out`), '' for one the mirror lacks, or for an abbreviated one
    it holds no commit or more than one under: an end of a window no read here can find,
    whose window is unknown."""
    from server.code.app.index import gitrepo

    if not (git_dir := await _mirror_dir(org, ns)):
        return git_dir, [""] * len(commits)
    ids = await gitrepo.spelled_out(git_dir, commits)
    lacks = set(await gitrepo.missing_commits(git_dir, [i for i in ids.values() if i]))
    return git_dir, ["" if ids[c] in lacks else ids[c] for c in commits]


async def spell_out(org: str, ns: str, delta: ScipDelta) -> None:
    """Give an uploaded `delta` the full ids of its commit and its base, as the entry's
    mirror here holds them: the rows, the marks and the watermark its apply writes then name
    each commit as every other build's do, and the order of two builds is read by the full
    id. One the mirror lacks, or holds more than one commit under, stays as the upload
    spelled it. No read where both are full. `OrderUnread` where a read of the mirror fails,
    and the batch waits."""
    short = [c for c in (delta.commit, delta.base) if c and not _FULL_SHA.fullmatch(c)]
    if not short:
        return
    try:
        _, ids = await _commits_here(org, ns, *short)
    except _unread_mirror() as e:
        raise OrderUnread(f"no read of the commit {short[0][:12]}: {caller_text(e)}") from e
    whole = {c: full for c, full in zip(short, ids, strict=True) if full}
    delta.commit = whole.get(delta.commit, delta.commit)
    delta.base = whole.get(delta.base, delta.base)


async def _untied(
    git_dir: str, commit: str, revisions: dict[str, tuple[str, str]]
) -> set[str] | None:
    """Of `revisions` (path -> the commit and blob of the fast tier's live row of the file,
    `file_revisions`), the paths whose row holds bytes a build at `commit` did not
    compile: indexed at a commit `commit` does not contain, by the mirror at `git_dir`
    (one it does not hold counts), with a blob other than the file's at `commit`. A row
    indexed at `commit` or an ancestor holds the bytes the build compiled or older ones the
    fast tier has yet to replace, and its stamp reads it as before; so does a row with no
    commit, older than the column. None when a read of the mirror fails."""
    from server.code.app.index import gitrepo

    asked = {p: rev for p, rev in revisions.items() if rev[0] and rev[0] != commit}
    if not asked:
        return set()
    try:
        beyond = await gitrepo.not_contained(git_dir, {c for c, _ in asked.values()}, commit)
        asked = {p: rev for p, rev in asked.items() if rev[0] in beyond}
        if not asked:
            return set()
        (blobs,) = (await gitrepo.blob_ids_at(git_dir, (commit,), set(asked))).values()
    except Exception as e:  # noqa: BLE001 — a caller that cannot read the mirror marks or waits
        logger.warning("compiler tier: rows not tied to %s: %s", commit[:12], e)
        return None
    return {p for p, (_, blob) in asked.items() if not blob or blob != blobs.get(p)}


# the stamp a watermark that is unset or cleared holds to, as the reads of it take it
_EPOCH = datetime(1970, 1, 1)


async def watermark_stamp(repo: CodeRepo, org: str, ns: str, tier: str) -> datetime:
    """The time `tier`'s watermark holds to, read as the newest any replica holds: its
    stamp, or the epoch while it is unset or cleared, as `scip_stale_paths` reads it. An
    apply ties the rows written up to it, read after the rounds (`_mark_stale`). An
    uploaded batch also reads it before it applies, and its move reads the rows written
    after the earlier of that stamp and the watermark's then (`mark_uncovered`,
    `scip_apply._mark_unlisted`): a pass that moves the stamp between the two
    (`restamp_current`) leaves no row unchecked."""
    with own_write_reads():
        entry = await repo.get_state_entry(org, ns, _WATERMARKS[tier])
    if not entry or not entry.get("value"):
        return _EPOCH
    return entry["updated_at"]


async def watermark_past(repo: CodeRepo, org: str, ns: str, tier: str, commit: str) -> str:
    """The commit that follows `commit` in the entry's history, by the entry's mirror
    here: the one `tier`'s watermark holds, or the later commit a late batch's move kept
    beside it (`moved_detail`), as that move took the watermark back from a later build
    whose rows stand. A batch of `commit` that applies then is late (`apply_delta`'s
    `late`): moved back, the watermark would vouch for its answers where the later build
    wrote others, as for a file whose bytes the two commits share and whose imports
    `commit`'s configuration resolved elsewhere, and its rows would replace that build's.
    '' when the watermark is unset, when neither commit follows `commit`, and when no
    mirror here holds them. `OrderUnread` when the mirror holds `commit` and a read of it
    or of the order fails: unordered, the batch would apply as an ordinary one, and its
    rows would replace those a late batch of its commit left."""
    from server.code.app.index import gitrepo
    from server.code.domain.index.compiler_tiers import moved_detail_of

    with own_write_reads():
        entry = await repo.get_state_entry(org, ns, _WATERMARKS[tier]) or {}
    held = str(entry.get("value") or "")
    # the kept commit first: a late move keeps one that follows the commit it moved to; an
    # abbreviation of `commit` is `commit`
    kept = moved_detail_of(entry.get("detail"))[2]
    others = [c for c in (kept, held) if c and not same_commit(c, commit)]
    if not held or not commit or not others:
        return ""
    try:
        git_dir = await _mirror_here(org, ns, commit)
    except _unread_mirror() as e:
        raise OrderUnread(f"no mirror read for {commit[:12]}: {caller_text(e)}") from e
    if not git_dir:
        if git_dir == "":
            logger.info("compiler tier: %s: no mirror here holds %s", ns, commit[:12])
        return ""
    for other in dict.fromkeys(others):
        try:
            later = await gitrepo.is_ancestor(git_dir, commit, other)
        except _unread_mirror() as e:
            raise OrderUnread(
                f"no ancestry read for {commit[:12]} and {other[:12]}: {caller_text(e)}"
            ) from e
        if later:
            return other
        if later is None:  # the mirror here lacks the later commit
            logger.info("compiler tier: %s: no mirror here holds %s", ns, other[:12])
    return ""


async def later_build_base(repo: CodeRepo, org: str, ns: str, tier: str, later: str) -> str:
    """The commit the build of `later` ran from, by `tier`'s watermark's detail
    (`moved_bases_of`): `later` is the later commit a late batch's move kept beside the
    commit it moved to, with the base it kept, or the commit the watermark holds, whose
    batch's move named its own (`watermark_past`). '' where the detail names none, as a
    native pass's move, an earlier release's batch, a batch that skipped a file and a Go
    batch write none (`scip_apply._listed_base`): the window from a late batch's commit to
    `later` then reads as no build's."""
    from server.code.domain.index.compiler_tiers import moved_bases_of, moved_detail_of

    with own_write_reads():
        entry = await repo.get_state_entry(org, ns, _WATERMARKS[tier]) or {}
    base, past_base = moved_bases_of(entry.get("detail"))
    if later and later == moved_detail_of(entry.get("detail"))[2]:
        return past_base
    return base if later and later == str(entry.get("value") or "") else ""


class Unbuilt(NamedTuple):
    """What `window_unbuilt` finds of a batch's window, or `_late_unbuilt` of the window
    past a late delta's commit: the files whose bytes the window between changed, or whose
    last build the batch does not vouch for (`_stray`), marked at the batch's commit
    (`commit`), and, by path, the files a build input that window changed
    can reach, each marked with `WINDOW_MARK` and the window no build covered for it, or
    every file the batch does not list where no mirror here can read the window, with the
    mark `_window_unknown` gives them (`reached`)."""

    paths: tuple[str, ...] = ()
    commit: str = ""
    reached: tuple[tuple[str, str], ...] = ()


# A TypeScript file's name without its extension: an `include` wildcard keeps one file of
# a name, so a window that adds or deletes one gives a project another file of that name,
# its bytes kept (`scip_ts_projects.same_name_files`).
_TS_NAME = re.compile(
    r"((?-i:\.d\.(ts|mts|cts))|\.(ts|tsx|mts|cts|js|jsx|mjs|cjs))$", re.IGNORECASE
)
_TS_ENDINGS = tuple(
    e for low in (".d.ts", ".d.mts", ".d.cts", *SUFFIXES["typescript"]) for e in (low, low.upper())
)


def _with_same_names(tier: str, paths: set[str]) -> set[str]:
    """`paths` and, for the TypeScript tier, every file of a name one of them has beside
    it, whatever its extension (`_TS_NAME`)."""
    if tier != "typescript":
        return paths
    names = {_TS_NAME.sub("", p) for p in paths if owns_path(tier, p)}
    return paths | {name + ending for name in names for ending in _TS_ENDINGS}


class _RowsAt(NamedTuple):
    """The commits a batch's window is read from, by its tier's watermark (`_rows_at`)."""

    held: str  # the watermark's
    kept: str  # the later one a late move kept beside it, whose build's rows stand
    left: tuple[bool, bool]  # whether what the build of each left holds at the batch's ends
    kept_at_held: bool  # whether what the kept one's build left holds at the watermark's
    held_at_kept: bool  # and what the watermark's build left, at the kept one
    builds: list[tuple[str, str]]  # each recorded build's commit and the one it ran from


async def _rows_at(
    repo: CodeRepo, org: str, ns: str, tier: str, base: str, commit: str
) -> _RowsAt | None:
    """Where `tier`'s rows hold, for the batch of `commit` built from `base`; None where the
    batch vouches for each row not marked, or the watermark is unset. A build listed each
    file whose rows moved since the commit it ran from (`moved_bases_of`), so the rows it
    left hold at both. Two such commits matter:
    - The other of the watermark's and the kept one (`kept_at_held`, `held_at_kept`: the
      watermark's build ran from the kept commit after a push back, so a batch built from the
      watermark's vouches for each row). Where each build ran from the other's commit, every
      row holds at both: over one window both ways, the second build listed only files the
      first had written, and left them.
    - The batch's base or commit (`left`). A late build is not counted: a file it lists whose
      rows it finds as a later build wrote them keeps that build's commit, so nothing tells
      it from one the late build left."""
    from server.code.domain.index.compiler_tiers import moved_bases_of, moved_detail_of

    with own_write_reads():
        entry = await repo.get_state_entry(org, ns, _WATERMARKS[tier]) or {}
    held = str(entry.get("value") or "")
    kept = moved_detail_of(entry.get("detail"))[2]
    ran_from, kept_from = moved_bases_of(entry.get("detail"))
    ends = (base, commit)
    kept_at_held, held_at_kept = same_commit(kept_from, held), same_commit(ran_from, kept)
    if not held or (same_commit(held, base) and (not kept or held_at_kept)):
        return None
    if kept_at_held and held_at_kept and any(same_commit(kept, end) for end in ends):
        return None
    left = (
        not kept and any(same_commit(ran_from, end) for end in ends),
        any(same_commit(kept_from, end) for end in ends),
    )
    builds = [(held, ran_from), (kept, kept_from)] if kept else [(held, ran_from)]
    return _RowsAt(held, kept, left, kept_at_held, held_at_kept, builds)


async def window_unbuilt(
    repo: CodeRepo, org: str, ns: str, tier: str, delta: ScipDelta, *, late: bool = False
) -> Unbuilt:
    """The files of `tier` an uploaded batch's move would vouch for though its build did
    not compile them: those it does not list whose bytes at the batch's base, the commit
    its build ran from, differ from the bytes the file's compiler rows were built from.
    Those are the bytes at the commit the tier's watermark holds, or, for a file the build
    of the later commit a late batch's move kept beside it wrote (`moved_detail`,
    `scip_row_commits`), at that later commit. They differ when a batch of a later window
    applies before the batch of the window between, as a producer's jobs can finish out of
    order. For the TypeScript tier, a file of a name an added or deleted file has beside it
    is one too, as a project's `include` keeps one file of a name
    (`_with_same_names`). Their marks hold the batch's commit. Empty for a tier dated by
    indexed_at, a batch with no base or a full one, one built from the commit its rows stand
    for, while the watermark is unset, and where no host here mirrors the entry.

    A `late` batch (`apply_delta`) marks files here only where its build ran from a commit
    that follows its own, as after a push back past the watermark's: it lists nothing the
    builds since that commit moved. For the Go tier, one of the commit the watermark holds
    marks none, as the batch of another module of its build did. Any other marks none here:
    the later rows it leaves are those of commits the branch can still hold. A file whose rows
    an earlier build moved, and whose change was put back before the late batch's commit, then
    reads as current.

    Where the deployment mirrors the entry but the mirror here lacks an end of the window,
    the watermark's commit, the kept one or the base, or cannot tell which commit an
    abbreviated one names (`_commits_here`), the window is unknown, and may have moved the
    rows of any file (`_window_unknown`). A file whose last build `_stray` tells the batch
    does not vouch for, as that of a commit a push dropped, is one too, though its bytes are
    the same at both ends; one such a build left with no row is not. A file the batch's own window
    changes is its build's, and is not marked, where the window's commit holds it as the
    batch's commit does, as after another batch of the same build, as each Go module's is,
    moved the watermark to the batch's commit (`_own_window`); where the two hold it
    differently, the window's change of it, which no build of the batch's commit
    built, counts as any other, as does each where the mirror here lacks the batch's commit,
    as one a fetch behind the upload. Where the window between changes a file the tier's build
    reads beside its sources (`build_input`; one that is a link, a Go module or workspace
    file or a TypeScript `.json` file or lockfile, counts as changed where the file it
    leads to does, `_changed_links`), or for the
    TypeScript tier adds or deletes a path or changes a link (`gitrepo.diff_moved`), which
    can move a package's export where the base holds a `package.json`, each file of the
    tier holding compiler rows that the batch does not list and that the change can reach
    (`_reach`) is one too, as the change can move its rows and leave its bytes: after a
    late move back,
    for a file the late batch wrote at the watermark's commit a change since that commit,
    and for any other a change since the kept one. Where such rows hold at both commits, the
    file is one only where a change since each of them reaches it, and none is where the
    build of that commit ran from the batch's base or commit (`_rows_at`): the window leads
    back there, and `_stray` names what that build wrote.
    Their marks hold `WINDOW_MARK` and the window no build covered for them, and the batch
    of exactly that window ends each one of a file it does not name (`end_window_marks`);
    a window two batches built, or a Go one, ends none, and a later unbuilt window that
    reaches the file replaces the mark (`mark_window_unbuilt`).
    `OrderUnread` when a read of the mirror fails: the batch waits for one that works."""
    from server.code.app.index import gitrepo

    base = delta.base.strip().lower()
    if tier in INDEXED_AT_TIERS or not base or FEATURE_FULL in delta.features:
        return Unbuilt()
    at = await _rows_at(repo, org, ns, tier, base, delta.commit)
    if at is None or (late and tier == "go" and same_commit(at.held, delta.commit)):
        return Unbuilt()
    held, kept = at.held, at.kept
    listed = {f.path for f in delta.files} | set(delta.deleted_files) | set(delta.skipped_files)
    try:
        git_dir, ids = await _commits_here(org, ns, held, kept, base, delta.commit)
        if git_dir is None or (late and not await _runs_back(git_dir, *ids[2:])):
            return Unbuilt()
        if at.held_at_kept and (not git_dir or not ids[1]):
            kept = ""  # read from the watermark's commit alone: a push can drop the kept one
        if not git_dir or not all((ids[0], ids[1] or not kept, ids[2])):
            return await _window_unknown(
                repo, org, ns, tier, delta, (held, kept, base), listed, left=at.left[0]
            )
        held, kept, base, commit = ids
        changed = set(await gitrepo.diff_name_only(git_dir, held, base, limit=sys.maxsize))
        since_kept: set[str] = set()
        if kept and kept != base:
            since_kept = set(await gitrepo.diff_name_only(git_dir, kept, base, limit=sys.maxsize))
        moved, reach_held, reach_kept = (
            await _typescript_moves(git_dir, (held, kept, base))
            if tier == "typescript" and (changed or since_kept)
            else (set(), set(), set())
        )
        if changed or since_kept:
            links = await input_links(git_dir, base, tier)
            if changed:
                changed |= await _changed_links(git_dir, held, base, links)
            if since_kept:
                since_kept |= await _changed_links(git_dir, kept, base, links)
        own_held, own_kept = (
            await _own_window(git_dir, (held, kept, base), commit, tier)
            if commit
            else (set(), set())
        )
        window = (base, delta.commit, commit)
        read_at = {held} if at.held_at_kept or not kept else {held, kept}
        stray = await _stray(
            repo, org, ns, tier, git_dir, at.builds, window, listed, read_at=read_at
        )
    except _unread_mirror() as e:
        raise OrderUnread(
            f"no read of the window {held[:12]}..{base[:12]}: {caller_text(e)}"
        ) from e
    beside = _with_same_names(tier, moved) - moved
    changed |= beside & _with_same_names(tier, changed & moved)
    since_kept |= beside & _with_same_names(tier, since_kept & moved)
    if at.held_at_kept:
        since_kept &= changed
    unbuilt = (changed - own_held) | (since_kept - own_kept)
    asked = sorted(p for p in unbuilt - listed if owns_path(tier, p))
    if kept and asked:
        with own_write_reads():
            rows = await repo.scip_row_commits(org, ns, asked)
        asked = [p for p in asked if p in (since_kept if _row_of(rows, p, kept) else changed)]
    reached = await _window_reached(
        repo,
        org,
        ns,
        tier,
        at,
        (held, kept, base),
        changed - own_held,
        since_kept - own_kept,
        listed | set(asked),
        moved=(reach_held - own_held, reach_kept - own_kept),
    )
    stray -= {p for p, _ in reached}  # each marked with the window that reaches it
    return Unbuilt(tuple(sorted({*asked, *stray})), delta.commit, reached)


def _row_of(rows: dict[str, set[str]], path: str, commit: str) -> bool:
    """Whether `rows` (`scip_row_commits`) hold one of `path` that a build at `commit`
    wrote, by either's spelling of it (`same_commit`)."""
    return any(same_commit(c, commit) for c in rows.get(path, ()))


async def _last_builds(
    repo: CodeRepo, org: str, ns: str, tier: str, listed: set[str]
) -> dict[str, str]:
    """Path -> the commit of the last build that wrote a compiler row of it
    (`scip_last_rows`), for each file of `tier` holding a live one, but `listed`."""
    rowed = await repo.live_scip_rowed_paths(org, ns)
    asked = sorted(p for p in rowed - listed if owns_path(tier, p))
    with own_write_reads():
        return {p: row.commit for p, row in (await repo.scip_last_rows(org, ns, asked)).items()}


async def _stray(
    repo: CodeRepo,
    org: str,
    ns: str,
    tier: str,
    git_dir: str,
    builds: list[tuple[str, str]],
    window: tuple[str, str, str],
    listed: set[str],
    *,
    read_at: set[str],
) -> set[str]:
    """The files of `tier`, but `listed`, whose last build is one the batch does not vouch
    for. A build can move the rows of a file whose bytes stay, as those of a file that
    imports a changed one, so no window's diff has to name it. `builds` is the watermark's
    commit and the kept one, each with the base its build ran from (`moved_bases_of`), and
    `read_at` those of the two that count as dropped below: not a kept one at which what the
    watermark's build left holds (`_rows_at`). `window` is the batch's base, its commit as
    uploaded and that by its full id. Two builds are such ones:
    - A build of `builds` that ran from the batch's base, or from its commit. The
      two windows share an end, so the batch's commit does not hold the change that moved a
      file that build wrote and the batch does not list: a commit since put it back, or a
      push dropped it. The recorded ids tell it, and two builds of one commit, as after a
      push back to it, count as one: a file the other build of that commit wrote is named
      though it holds. A file another build moved, and one of `builds` that is late found as
      that build wrote it, is not told: it reads as current past a revert of its change.
    - A build at a commit neither the batch's base nor its commit contains, as one a push
      dropped (`_outside`). None while they contain each of `read_at`, and none where the
      mirror lacks the batch's commit (''), where a dropped commit and one the batch's
      follows look the same."""
    base, named, commit = window
    ended = [
        at
        for at, start in builds
        if not same_commit(at, named) and (same_commit(start, base) or same_commit(start, named))
    ]
    dropped = commit and await _outside(git_dir, read_at, (base, commit))
    if not ended and not dropped:
        return set()
    built = await _last_builds(repo, org, ns, tier, listed)
    gone = await _outside(git_dir, set(built.values()), (base, commit)) if dropped else set()
    return {p for p, at in built.items() if at in gone or any(same_commit(at, e) for e in ended)}


async def _runs_back(git_dir: str, base: str, commit: str) -> bool:
    """Whether the build of `commit` ran from a commit that follows it, as after a push back
    to it, by the mirror at `git_dir`. No where the mirror lacks either (''), as nothing then
    tells a push back from a base a rewrite of `commit` dropped, and what a later build wrote
    reads as current until the next batch."""
    from server.code.app.index import gitrepo

    if not git_dir or not base or not commit or base == commit:
        return False
    return bool(await gitrepo.is_ancestor(git_dir, commit, base))


async def _outside(git_dir: str, commits: set[str], tips: tuple[str, ...]) -> set[str]:
    """Those of `commits`, as the rows spell them, that none of `tips` contains, by the
    mirror at `git_dir` (`gitrepo.not_contained`): one it does not hold, or an abbreviated
    one it cannot tell (`gitrepo.spelled_out`), is among them, and '', the commit of a row
    older than the column, is not."""
    from server.code.app.index import gitrepo

    ids = await gitrepo.spelled_out(git_dir, commits)
    outside = {i for i in ids.values() if i}
    for tip in tips:
        outside = await gitrepo.not_contained(git_dir, outside, tip)
    return {c for c in commits if c and (not ids[c] or ids[c] in outside)}


async def _window_unknown(
    repo: CodeRepo,
    org: str,
    ns: str,
    tier: str,
    delta: ScipDelta,
    commits: tuple[str, str, str],
    listed: set[str],
    *,
    left: bool,
) -> Unbuilt:
    """What `window_unbuilt` finds where no mirror here can read the window from the
    watermark's commit or the kept one to the batch's base (`commits`): each file of `tier`
    holding compiler rows that the batch does not list (`listed`), any of which the window
    may have moved. Their marks hold `WINDOW_MARK` and that window, which the batch of
    exactly it ends as it ends a read one's (`end_window_marks`), or the batch's commit
    where that window has no one name: after a late move back, whose two windows end at one
    base, for an end that is no full commit id, and for the Go tier, no batch of which ends
    a window's mark.

    The ids answer three cases with no mirror. Without a late move back, no file is marked
    where the watermark holds the batch's base, nor where it holds the batch's commit:
    another batch of its build, one Go module's, moved it there and marked the window. After
    one to the batch's commit, the files that build wrote are left out: this batch's move,
    which no mirror tells is late, keeps no later commit for the next batch to read the
    others against. Where the watermark's build ran from the batch's base or from its
    commit, the rows that build left hold there (`left`, `_rows_at`), and only the files it
    wrote are marked."""
    held, kept, base = commits
    if not kept and (same_commit(held, base) or same_commit(held, delta.commit)):
        return Unbuilt()
    if left:
        built = await _last_builds(repo, org, ns, tier, listed)
        return Unbuilt(tuple(sorted(p for p in built if same_commit(built[p], held))), delta.commit)
    logger.info(
        "compiler tier: %s: no mirror here holds both %s and %s: the window before the"
        " batch of %s is unknown, and each file it does not list is marked",
        ns,
        (kept or held)[:12],
        base[:12],
        delta.commit[:12],
    )
    named = tier != "go" and not kept and all(_FULL_SHA.fullmatch(c) for c in (held, base))
    mark = f"{WINDOW_MARK}{held}..{base}" if named else delta.commit
    if same_commit(held, delta.commit):
        built = await _last_builds(repo, org, ns, tier, listed)
        listed = listed | {p for p in built if same_commit(built[p], held)}
    rowed = await repo.live_scip_rowed_paths(org, ns)
    asked = sorted(p for p in rowed - listed if owns_path(tier, p))
    return Unbuilt((), delta.commit, tuple((p, mark) for p in asked))


async def _typescript_moves(
    git_dir: str, commits: tuple[str, str, str]
) -> tuple[set[str], set[str], set[str]]:
    """For a TypeScript window `window_unbuilt` reads: the paths it adds or deletes from the
    watermark's commit or the kept one to the base, and the paths that can move a package's
    export from each of the two (`gitrepo.diff_moved`: those and the links it changes),
    none where the base holds no `package.json` (`_reach`). An `include` gives a project
    another file of a name only where one is added or deleted beside it, as the harness's
    `same-name` reads a window, and a package's export another source where one is, or
    where a link on the way to one changes."""
    from server.code.app.index import gitrepo

    held, kept, base = commits
    moved_held, relinked_held = map(set, await gitrepo.diff_moved(git_dir, held, base))
    moved_kept, relinked_kept = moved_held, relinked_held
    if kept and kept != held:
        moved_kept, relinked_kept = map(set, await gitrepo.diff_moved(git_dir, kept, base))
    reach_held, reach_kept = moved_held | relinked_held, moved_kept | relinked_kept
    if (reach_held or reach_kept) and not await _holds_package(git_dir, base):
        reach_held, reach_kept = set(), set()  # no export to move: `_reach`
    return moved_held | moved_kept, reach_held, reach_kept


async def _own_window(
    git_dir: str, commits: tuple[str, str, str], commit: str, tier: str
) -> tuple[set[str], set[str]]:
    """The paths a batch's own window, from its base to `commit`, changes, to leave out of
    the window from the watermark's commit and of the one from the kept commit
    (`commits`: the watermark's, the kept and the base): of those, each one that window's
    commit holds as `commit` holds it, so the build of `commit` covers the window's change
    of it, as where another batch of the same build, one Go module's, moved the watermark
    to `commit`, or where the own window put back what the earlier window changed. A path
    the two commits hold differently is the earlier window's change, which no build of
    `commit` built, and stays in that window. A build input of `tier` that is a link
    (`input_links`) counts by what it reads (`_changed_links`), as the windows count it."""
    from server.code.app.index import gitrepo

    held, kept, base = commits
    at_commit = await input_links(git_dir, commit, tier) if base != commit else set()

    async def changes(since: str) -> set[str]:
        found = set(await gitrepo.diff_name_only(git_dir, since, commit, limit=sys.maxsize))
        return found | await _changed_links(git_dir, since, commit, at_commit)

    if not (own := await changes(base)):
        return set(), set()
    held_own = own - await changes(held)
    kept_own = own - await changes(kept) if kept else set()
    return held_own, kept_own


async def _window_reached(
    repo: CodeRepo,
    org: str,
    ns: str,
    tier: str,
    at: _RowsAt,
    commits: tuple[str, str, str],
    changed: set[str],
    since_kept: set[str],
    left_out: set[str],
    *,
    moved: tuple[Collection[str], Collection[str]] = ((), ()),
) -> tuple[tuple[str, str], ...]:
    """The files of `tier` holding compiler rows, but `left_out`, that a build input the
    window between the watermark's commit and the batch's base changed can reach
    (`_reach`), each with the `WINDOW_MARK` of the window no build covered for it
    (`window_unbuilt`). After a late move back, a file the late batch wrote after the kept
    commit's build, at the watermark's commit, counts every change since that commit, and any
    other only what changed since the kept one, whose build covered the window up to it.
    Where the rows of either kind hold at both commits (`_rows_at`), one is marked only
    where a change since each reaches it, and where they hold at the batch's base or commit
    too (`left`), none is. `commits` is the watermark's, the kept and the base, and `moved`
    the files each of the two windows added or deleted, or changed where a link lies at
    either end (`gitrepo.diff_moved`)."""
    held, kept, base = commits
    if at.left[0]:
        changed, moved = set(), ((), moved[1])
    if at.left[1]:
        since_kept, moved = set(), (moved[0], ())
    modules, works = await _workspace_layout(repo, org, ns, tier, {*changed, *since_kept}, base)
    layout = {"modules": modules, "workspaces": works}
    kept_reach = _reach(tier, since_kept, moved[1], **layout) if kept else set()
    reach = _reach(tier, changed, moved[0], **layout)
    if not (reach or kept_reach):
        return ()
    rowed = await repo.live_scip_rowed_paths(org, ns)
    candidates = sorted(p for p in rowed - left_out if owns_path(tier, p))
    built: dict[str, set[str]] = {}
    if kept and candidates:
        with own_write_reads():
            built = await repo.scip_row_commits(org, ns, candidates)
    reached = []
    for p in candidates:
        late = not kept or (_row_of(built, p, held) and not _row_of(built, p, kept))
        at_held = late or at.held_at_kept
        at_kept = bool(kept) and (at.kept_at_held or not late)
        if (_under(p, reach) or not at_held) and (_under(p, kept_reach) or not at_kept):
            since = held if at.held_at_kept or not at_kept else kept
            reached.append((p, f"{WINDOW_MARK}{since}..{base}"))
    return tuple(reached)


async def _late_unbuilt(
    repo: CodeRepo,
    org: str,
    ns: str,
    tier: str,
    commit: str,
    later: str,
    written: set[str],
    *,
    later_base: str = "",
) -> Unbuilt:
    """What a late delta of `commit` leaves unbuilt of the files whose rows it wrote and no
    later build up to `later` wrote (`written`): the later build, which did not list them,
    vouched for its own rows of each at `later`, and the late move takes the watermark back
    to `commit`, which vouches for these, though the window from `commit` to `later` can
    have moved them. Of those holding compiler rows, the files whose bytes that window
    changed, and for the TypeScript tier each file of a name a file it added or deleted has
    beside it (`_with_same_names`), are marked at `commit`; each other one that
    a build input the window changed, or for the TypeScript tier a path it added or deleted
    or a link it changed (`gitrepo.diff_moved`) where `later` holds a `package.json`, can
    reach (`_reach`, with the Go module layout where a workspace file changed,
    `_workspace_layout`, and a build input that is a link, a Go module or workspace file
    or a TypeScript `.json` file or lockfile, counted as changed where the file it leads
    to did, `_changed_links`) is marked with `WINDOW_MARK`
    and that window, the mark the next
    batch from `later` gives a file the late batch wrote at the watermark's commit
    (`_window_reached`), so that batch keeps it, and the batch of
    exactly that window ends it where it does not name the file, but for the Go tier
    (`end_window_marks`). Empty for
    a tier dated by indexed_at, and where the build of `later` ran from `commit`
    (`later_base`, `later_build_base`): built over exactly that window, it listed each file
    whose rows the window moved, and each file the window changed, as a batch's own
    window's files are its build's (`window_unbuilt`), so no file the late batch wrote is
    one. `OrderUnread` when a read of the mirror fails, and the batch waits; raises where no
    mirror here holds `commit`, which `watermark_past` read: the batch fails, its files
    marked, as `_written_past` does."""
    from server.code.app.index import gitrepo

    if not written or tier in INDEXED_AT_TIERS or same_commit(later_base, commit):
        return Unbuilt()
    changed: set[str] = set()
    moved: list[str] = []
    try:
        git_dir = await _mirror_here(org, ns, commit)
        if git_dir:
            # its full id, as the batch of the window names it (`end_window_marks`)
            later = (await gitrepo.spelled_out(git_dir, [later]))[later] or later
            changed = set(await gitrepo.diff_name_only(git_dir, commit, later, limit=sys.maxsize))
            if tier == "typescript" and changed:
                added_or_deleted, relinked = await gitrepo.diff_moved(git_dir, commit, later)
                changed |= _with_same_names(tier, set(added_or_deleted))
                moved = [*added_or_deleted, *relinked]
                if moved and not await _holds_package(git_dir, later):
                    moved = []  # no export to move: `_reach`
            if changed:
                links = await input_links(git_dir, later, tier)
                changed |= await _changed_links(git_dir, commit, later, links)
    except _unread_mirror() as e:
        raise OrderUnread(
            f"no read of the window {commit[:12]}..{later[:12]}: {caller_text(e)}"
        ) from e
    if not git_dir:
        raise RuntimeError(f"no mirror here holds {commit[:12]}, which the watermark follows")
    rowed = await repo.scip_rowed_paths(org, ns, sorted(written))
    modules, works = await _workspace_layout(repo, org, ns, tier, changed, later)
    reach = _reach(tier, changed, moved, modules=modules, workspaces=works)
    window = f"{WINDOW_MARK}{commit}..{later}"
    reached = tuple((p, window) for p in sorted(rowed - changed) if _under(p, reach))
    return Unbuilt(tuple(sorted(rowed & changed)), commit, reached)


_GO_WORKSPACE_FILES = ("go.work", "go.work.sum")
# The `go.mod` or `go.work` files a read of a namespace's Go layout returns at most
# (`go_named_dirs`), the cap of `live_paths_named`.
_GO_MODULES_READ = 4000


async def go_named_dirs(
    repo: CodeRepo, org: str, ns: str, name: str, commit: str
) -> tuple[set[str], bool]:
    """The directories ('' for the root) of the namespace's files named `name`, its
    `go.mod` or `go.work` files, at most `_GO_MODULES_READ` of them, and whether more were
    left past those: a module the read lacks can then hold a file that the layout gives a
    module above it, and a workspace the read lacks can hold a module whose sibling's
    `go.mod` changed. Where a mirror here holds `commit`, they are those of its tree
    (`_tree_named`), as the tier's build reads the checkout, a file the fast tier's scope
    leaves out included; `OrderUnread` where its read fails, and the batch waits. Else, for
    an entry the deployment configures, whose fast tier reads the tree at its scope and
    through its denylist (`path_prefixes`, `exclude`, the built-in rules, the ignore file,
    `.gitattributes`), any of which can leave a `go.mod` or `go.work` out, no file is known
    and the read counts as cut; for a namespace only uploads feed, they are those of the
    live files the fast tier holds (`live_paths_named`)."""
    from server.code.domain.index.repos import repo_for_namespace

    found: list[str] | None = None
    try:
        if git_dir := await _mirror_here(org, ns, commit):
            found = await _tree_named(git_dir, commit, name, _GO_MODULES_READ + 1)
    except _unread_mirror() as e:
        raise OrderUnread(f"no read of the {name} files at {commit[:12]}: {caller_text(e)}") from e
    if found is None:
        if repo_for_namespace(org, ns) is not None:
            return set(), True
        with own_write_reads():
            found = await repo.live_paths_named(org, ns, name, limit=_GO_MODULES_READ + 1)
    dirs = {p.rpartition("/")[0] for p in found[:_GO_MODULES_READ]}
    return dirs, len(found) > _GO_MODULES_READ


async def _tree_named(git_dir: str, commit: str, name: str, limit: int) -> list[str]:
    """The paths of the files named `name` at `commit`, sorted, at most `limit`: a diff
    from the empty tree over the name's pathspecs at the root and below lists only those."""
    from server.code.app.index import gitrepo

    out = await gitrepo.run(
        git_dir,
        *("diff", "--name-only", "-z", "--no-renames", "--end-of-options", _EMPTY_TREE, commit),
        *("--", name, f"*/{name}"),
    )
    return sorted(p for p in gitrepo.nul_fields(out) if p.rpartition("/")[2] == name)[:limit]


async def input_links(git_dir: str, commit: str, tier: str) -> set[str]:
    """The build inputs of `tier` at `commit` (`build_input`) that are links, by the modes
    of a diff from the empty tree over their pathspecs (`build_input_specs`): a Go module
    or workspace file, or a TypeScript `.json` file (a manifest or a tsconfig among them)
    or lockfile, each of which changes with what it leads to, with no change of its own
    path (`_changed_links`). Empty for another tier."""
    from server.code.app.index import gitrepo

    if not (specs := build_input_specs(tier)):
        return set()
    records = await gitrepo.diff_raw(git_dir, _EMPTY_TREE, commit, *specs)
    return {
        path
        for _, mode, _, path in records
        if mode == gitrepo.LINK_MODE and build_input(tier, path)
    }


async def _changed_links(git_dir: str, since: str, commit: str, links: set[str]) -> set[str]:
    """Of `links`, the build inputs at `commit` that are links (`input_links`), those
    whose read, the file each leads to in the tree, holds other bytes at `since` than at
    `commit`, or leads out of the tree, to nothing or round in a loop at either: the go
    command and the TypeScript compiler read what such a link leads to, as the native pass
    and the harnesses read it (`scip_go_delta._linked_module_files`,
    `scip_ts_projects.manifest_links`). One read of both commits through the links
    (`blob_ids_of` with `follow`); none for a window of no commits."""
    from server.code.app.index import gitrepo

    if not links or since == commit:
        return set()
    read = await gitrepo.blob_ids_of(git_dir, dict.fromkeys((since, commit), links), follow=True)
    return {p for p in links if not (was := read[since].get(p)) or was != read[commit].get(p)}


async def go_links_changed(org: str, ns: str, since: str, commit: str) -> set[str]:
    """`_changed_links` from `since` to `commit` by the entry's mirror: none where no
    mirror here holds `commit`, or where it lacks `since`, whose window no read here
    covers; `OrderUnread` where a read of it fails, and the batch waits."""
    try:
        git_dir, (start, end) = await _commits_here(org, ns, since, commit)
        if git_dir and start and end:
            links = await input_links(git_dir, end, "go")
            return await _changed_links(git_dir, start, end, links)
    except _unread_mirror() as e:
        raise OrderUnread(
            f"no read of the Go links of {since[:12]}..{commit[:12]}: {caller_text(e)}"
        ) from e
    return set()


async def _workspace_layout(
    repo: CodeRepo, org: str, ns: str, tier: str, changed: set[str], commit: str
) -> tuple[set[str] | None, set[str] | None]:
    """The Go layout `_reach` reads the module files and workspace files of `changed` with:
    the `go.mod` directories of the tree at the window's head `commit` (`go_named_dirs`)
    and those of each `go.mod` the window changed, which can be gone, and, where a `go.mod`
    or `go.sum` changed, its `go.work` directories and those of each `go.work` the window
    changed. Either is None, read nowhere, where the tier is not Go or no file it serves
    changed, the modules where their read stopped at its cap; the workspaces' cut read is
    the root's, a workspace every file is in."""
    if tier != "go":
        return None, None
    named = [p.rpartition("/") for p in changed]
    workspaces = None
    if any(name in ("go.mod", "go.sum") for _, _, name in named):
        found, cut = await go_named_dirs(repo, org, ns, "go.work", commit)
        workspaces = {""} if cut else found | {d for d, _, name in named if name == "go.work"}
    if not (workspaces or any(name in _GO_WORKSPACE_FILES for _, _, name in named)):
        return None, workspaces
    dirs, cut = await go_named_dirs(repo, org, ns, "go.mod", commit)
    modules = None if cut else dirs | {d for d, _, name in named if name == "go.mod"}
    return modules, workspaces


def _reach(
    tier: str,
    changed: Collection[str],
    moved: Collection[str] = (),
    *,
    modules: Collection[str] | None = None,
    workspaces: Collection[str] | None = None,
) -> set[str]:
    """The directories whose files a window's change of `tier`'s build inputs
    (`build_input`) can move the rows of, its bytes kept, as the tier's harness rebuilds
    them: a Go module's directory for its `go.mod` or `go.sum`, and for a Go workspace's
    `go.work` or `go.work.sum` the directory of each module in its directory or below, of
    the namespace's `modules` (every `go.mod` directory, '' for the root), as the go
    command reads the first `go.work` it finds from a module's directory up: a file below
    the workspace's directory of a module above it is not reached, and without `modules`,
    as when their read stopped at its cap (`go_named_dirs`), the workspace's own. A
    `go.mod` or `go.sum` reaches each of `workspaces` (the directories of the namespace's
    `go.work` files) as its `go.work` does: the go command runs MVS over the requirements
    of every module the `go.work` uses and applies their `replace` directives
    workspace-wide, and a `go.work` can use a module outside its directory (`use ../b`),
    which the server, reading no `go.work`, cannot tell from one it does not use. The
    modules in the workspace's directory or below stand for those that read it. Without
    `workspaces` it reaches its own module alone. '' (every file) for any other, as a
    TypeScript manifest's `exports` or a tsconfig another project extends can retarget an
    import anywhere, and a cmake file can move any translation unit's flags. For the
    TypeScript tier a path the window added or deleted, or a link it changed where a link
    lies at either end (`moved`, `gitrepo.diff_moved`, which a caller leaves empty where
    the tree holds no `package.json`, `_holds_package`) reaches every file too: a
    package's export resolves to the first file of the forms its target can have,
    `src/index.ts` before `src/index/index.ts` for `./dist/index.js` and `src/api.ts` before
    `api.ts` for `./dist/api.js`, through a link on the way to it, and a pattern export to
    each entry of the first of its roots that holds one, a file of any name or a
    directory, so adding or deleting one, or retargeting a link on the way to one, can move
    the import of each member that names the package. This over-approximates the harness,
    which rebuilds every member only where the path moves an alias its paths rewrite
    writes, or without it the source a package linked in node_modules resolves its export
    to, or a link changes (`scip_ts_projects.sources_moved`): the
    server reads no manifest, so it counts each such path of a window. An edit of a file
    that is no link at either end moves no export."""
    out: set[str] = set()
    manifest = False
    for path in changed:
        if not build_input(tier, path):
            continue
        directory, _, name = path.rpartition("/")
        if tier == "go" and name in _GO_WORKSPACE_FILES:
            out |= _in_workspace(directory, modules)
        elif tier == "go" and name in ("go.mod", "go.sum"):
            out.add(directory)
            manifest = True
        else:
            out.add("")
    if manifest:  # whichever changed, once
        for w in workspaces or ():
            out |= _in_workspace(w, modules)
    if tier == "typescript" and moved:
        out.add("")
    return out


# git's empty tree, which every repository reads: a diff from it lists a commit's tree
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


async def _holds_package(git_dir: str, commit: str) -> bool:
    """Whether the tree at `commit` holds a `package.json`, a link named so included, as
    the harness's paths rewrite reads a package's manifest through a link
    (`scip_ts_paths.workspace_packages`): without one, no path a window adds or deletes
    moves an export (`_reach`). A window that adds, changes or deletes one changes a build
    input (`build_input`), which reaches every file whatever this answers, so the tree at
    the window's head stands for both its ends. The listing stops at its first path."""
    from server.code.app.index import gitrepo

    out, _cut = await gitrepo.run_bounded(
        git_dir,
        *("diff", "--name-only", "-z", "--no-renames", "--end-of-options", _EMPTY_TREE, commit),
        *("--", "package.json", "*/package.json"),
        max_bytes=1,
    )
    return bool(out)


def _in_workspace(directory: str, modules: Collection[str] | None) -> set[str]:
    """The directories a Go workspace at `directory` reaches: those of `modules` in it or
    below it, or, without `modules`, `directory` itself."""
    if modules is None:
        return {directory}
    return {m for m in modules if m == directory or _under(m, {directory})}


def _under(path: str, directories: set[str]) -> bool:
    """Whether `path` lies below one of `directories` ('' for the root): its directories
    walked up against the set, so a path costs its depth, not the number of directories."""
    if "" in directories:
        return True
    d = path
    while d := d.rpartition("/")[0]:
        if d in directories:
            return True
    return False


async def mark_window_unbuilt(
    repo: CodeRepo, org: str, ns: str, tier: str, unbuilt: Unbuilt
) -> None:
    """Mark stale each file `window_unbuilt` or `_late_unbuilt` found, `MARKS_PAGE` at a
    time: one of `paths`, if it holds compiler rows, at the batch's commit, and one of
    `reached` with the mark given there. A file with a mark in force
    keeps it, but for one holding another window's `WINDOW_MARK`, which this batch marks at
    its commit: the batch of that window would end it, though this window is still unbuilt.
    A `REVISION_MARK` gives way too, as a move whose read ties the file's row to the mark's
    commit ends it (`end_tied_marks`): to the mark this batch gives the file where the row
    ties already (`_tied`), else to one at the batch's commit. A delta of the tier that
    applies or deletes the file ends the mark, as the late batch of the window does, and the
    batch of that window ends a window's mark of a file it does not name but for the Go tier
    (`end_window_marks`). The marks in force are read in lists that each fit one HTTP form
    field (`chunks`)."""
    prefix = f"{SCIP_STALE_PREFIX}{tier}:"
    marks = dict(unbuilt.reached)  # each read as rowed already
    paths = list(unbuilt.paths)
    for start in range(0, len(paths), MARKS_PAGE):
        rowed = await repo.scip_rowed_paths(org, ns, paths[start : start + MARKS_PAGE])
        marks |= dict.fromkeys(rowed, unbuilt.commit)
    todo = sorted(marks)
    for start in range(0, len(todo), MARKS_PAGE):
        page = todo[start : start + MARKS_PAGE]
        standing_marks: dict[str, str] = {}
        with own_write_reads():
            for part in chunks([prefix + p for p in page]):
                standing_marks |= await repo.get_states(org, ns, part)
        revised = {
            p: standing[len(REVISION_MARK) :]
            for p in page
            if (standing := standing_marks.get(prefix + p, "")).startswith(REVISION_MARK)
        }
        tied = await _tied(repo, org, ns, revised) if revised else set()
        rows = {}
        for p in page:
            standing = standing_marks.get(prefix + p, "")
            if not standing or p in tied:
                rows[prefix + p] = marks[p]
            elif standing.startswith((WINDOW_MARK, REVISION_MARK)) and standing != marks[p]:
                rows[prefix + p] = unbuilt.commit
        if rows:
            check_held()
            await repo.set_states(org, ns, rows)


async def window_files_named(
    org: str, ns: str, held: str, commit: str, names: Collection[str]
) -> list[str] | None:
    """The files named one of `names` that the window from the watermark's commit `held`
    to a batch's `commit` changes, by the entry's mirror, as a Go module's `go.mod`: none
    while the watermark is unset or holds `commit`, or where no entry mirrors the namespace
    here (`_mirror_dir`), which no read finds. None, logged, where the deployment mirrors
    the entry but no mirror here holds both commits, as one a fetch behind the upload, or
    one that lost `held` after the branch was rewritten, or tells which commit an
    abbreviated one names (`_commits_here`): the window is unknown, and read as no change,
    the window's `go.mod`, or a `go.work` it deletes, which no live row names, would leave
    the files it reaches as their older build wrote them, and the move would vouch for
    them. `OrderUnread` where a read of it fails, and the batch waits."""
    from server.code.app.index import gitrepo

    if not held or same_commit(held, commit):
        return []
    try:
        git_dir, (start, end) = await _commits_here(org, ns, held, commit)
        if git_dir is None:
            return []
        if not (git_dir and start and end):
            logger.info(
                "compiler tier: %s: no mirror here holds %s and %s: the window is unknown",
                ns,
                held[:12],
                commit[:12],
            )
            return None
        changed = await gitrepo.diff_name_only(git_dir, start, end, limit=sys.maxsize)
    except _unread_mirror() as e:
        raise OrderUnread(
            f"no read of the window {held[:12]}..{commit[:12]}: {caller_text(e)}"
        ) from e
    return sorted(p for p in changed if p.rpartition("/")[2] in names)


# The `<revision>:<path>` names `built_against` reads for one batch at most: a namespace's
# files can each have a newest build of their own, and a dependency bump can change every
# module's `go.mod` below one workspace.
_BUILT_NAMES = 100_000


async def built_against(
    org: str,
    ns: str,
    commit: str,
    rows: dict[str, set[str]],
    reach: Mapping[str, Sequence[frozenset[str]]],
) -> set[str]:
    """Of the files `reach` names, each with the files beside it that its build reads (a Go
    module's `go.mod`), in sets, those whose newest build read each of them as `commit`
    holds it, by the entry's mirror: the commit among those of the file's compiler rows (`rows`,
    `scip_row_commits`) that contains every other one holds the same blob of each, read
    through a link to the file it leads to, or the same absence, as `commit`; a link that
    leads out of the tree or to nothing at `commit` tells no bytes, and agrees with none. A
    build that applies a file writes one of its rows at its commit, unchanged or not
    (`_apply_file`), so the file's rows are that build's. No file is among them where no
    mirror here holds `commit` or a read of it fails (logged), nor one whose rows hold a
    commit the mirror lacks, or none that contains the others, nor one with no such file
    beside it or one whose name a batch read cannot carry. Files that share a set of files
    beside them (`scip_apply._reaching` gives the modules below a workspace one) read and
    compare it once per newest commit. Each newest commit is read for the files beside its
    own files alone, and `commit` for those of them all. The newest commits are taken
    `commit` first, each charged the names it adds to both reads, its sets' names counted
    before they are joined: past `_BUILT_NAMES` names, the newest commits left are not
    read, and no file of theirs is among them, one built at `commit` too, nor is one whose
    newest commit is past the ancestry read's bound (`_newest_builds`)."""
    from server.code.app.index import gitrepo

    if not reach or not (git_dir := await _mirror_for(org, ns, commit)):
        return set()
    at = commit.strip().lower()
    built = {p: frozenset(c.strip().lower() for c in rows.get(p, ())) for p in reach}
    beside = {p: tuple(parts) for p, parts in reach.items()}  # each set is kept as is
    try:
        shas = {c for commits in built.values() for c in commits if _FULL_SHA.fullmatch(c)}
        held = shas - set(await gitrepo.missing_commits(git_dir, sorted(shas)))
        sets = {commits for commits in built.values() if commits and commits <= held}
        newest = await _newest_builds(git_dir, sets)
        # by newest commit, the sets of files its builds read, each as `reach` shares it
        reads: dict[str, set[frozenset[str]]] = {}
        for p, commits in built.items():
            if commits in newest:
                reads.setdefault(newest[commits], set()).update(beside[p])
        asked: dict[str, set[str]] = {}
        target: set[str] = set()
        left = _BUILT_NAMES
        for top in sorted(reads, key=lambda c: (c != at, c)):
            if sum(map(len, reads[top])) > left:
                break
            names = set().union(*reads[top])
            if (left := left - len(names - target) - len(names) * (top != at)) < 0:
                break
            target |= names
            if top != at:
                asked[top] = names
        if target:
            asked[at] = target
        blobs = await gitrepo.blob_ids_of(git_dir, asked, follow=True) if asked else {}
    except _unread_mirror() as e:
        logger.warning(
            "compiler tier: %s: no read of the builds' manifests at %s: %s",
            ns,
            commit[:12],
            caller_text(e),
        )
        return set()
    same: dict[tuple[str, frozenset[str]], bool] = {}

    def agrees(last: str, files: frozenset[str]) -> bool:
        if (last, files) not in same:
            same[last, files] = (
                last in blobs
                and not any("\n" in f or "\r" in f for f in files)
                and all((b := blobs[at].get(f)) != "" and blobs[last].get(f) == b for f in files)
            )
        return same[last, files]

    return {
        p
        for p, parts in beside.items()
        if any(parts) and (last := newest.get(built[p])) and all(agrees(last, f) for f in parts)
    }


# The commit pairs `_newest_builds` asks the mirror's ancestry about for one batch at most:
# each file's rows can hold a base its builds share beside a build of its own. Finding the
# pairs a set adds reads each commit of it against the others, at most ten times as many.
_ANCESTRY_PAIRS = 100_000
_ANCESTRY_READ = 10 * _ANCESTRY_PAIRS


async def _newest_builds(
    git_dir: str, sets: Collection[frozenset[str]]
) -> dict[frozenset[str], str]:
    """Each of `sets`, the commits of a file's compiler rows, with the one of them that
    contains every other one, by the mirror at `git_dir`: a set of one commit is its own,
    and one where none contains the others has none. A commit is asked only about the
    commits it shares a set with, one ancestry read per commit (`not_contained`): files of
    4,000 builds over one shared base ask 8,000 pairs, not each commit about every other
    one (16,004,000). The sets are taken smallest first, each charged the pairs it adds
    to those of the sets before it; one that does not fit in `_ANCESTRY_PAIRS` is passed
    over, and once a set's own pairs exceed that bound, as each later one's do, or the
    pairs read to find what the sets add pass `_ANCESTRY_READ`, so are the rest. A set
    passed over has none, and its files read as unbuilt."""
    from server.code.app.index import gitrepo

    newest = {commits: next(iter(commits)) for commits in sets if len(commits) == 1}
    peers: dict[str, set[str]] = {}
    asked: list[frozenset[str]] = []
    left, read = _ANCESTRY_PAIRS, _ANCESTRY_READ
    for commits in sorted((s for s in sets if len(s) > 1), key=lambda s: (len(s), sorted(s))):
        own = len(commits) * (len(commits) - 1)
        if own > _ANCESTRY_PAIRS or (read := read - own) < 0:
            break
        added = {c: commits - {c} - peers.get(c, set()) for c in commits}
        if (cost := sum(map(len, added.values()))) > left:
            continue
        left -= cost
        asked.append(commits)
        for c, more in added.items():
            peers.setdefault(c, set()).update(more)
    outside = {c: await gitrepo.not_contained(git_dir, peers[c], c) for c in sorted(peers)}
    for commits in asked:
        if top := next((c for c in sorted(commits) if not commits & outside[c]), ""):
            newest[commits] = top
    return newest


async def end_window_marks(repo: CodeRepo, org: str, ns: str, tier: str, delta: _Delta) -> None:
    """Empty each mark of `tier` that holds `WINDOW_MARK` and the window of an uploaded
    `delta`, from its base to its commit, of a file it does not name: a batch past that
    window marked the files a build input the window changed could reach
    (`window_unbuilt`), and this delta, built over the window, holds each file whose rows
    the window moved. A delta with no base ends none, nor does a Go one: the producer
    uploads a batch per module, which holds only its module's files: a module whose
    `go.mod` or `go.sum` changed, or a `go.work` or `go.work.sum` in its directory or above
    it, or, below a `go.work` there, any `go.mod` or `go.sum`, lists every file it builds,
    which ends their marks, and the rest wait for a delta of each file or a full run."""
    if tier == "go" or not isinstance(delta, ScipDelta):
        return
    if not (base := delta.base.strip().lower()):
        return
    window = f"{WINDOW_MARK}{base}..{delta.commit.strip().lower()}"
    with own_write_reads():
        marked = await repo.scip_stale_marks(org, ns, tier, value=window)
    named = {f.path for f in delta.files} | set(delta.deleted_files) | set(delta.skipped_files)
    if ended := sorted(marked - named):
        check_held()
        prefix = f"{SCIP_STALE_PREFIX}{tier}:"
        for start in range(0, len(ended), MARKS_PAGE):
            page = ended[start : start + MARKS_PAGE]
            await repo.set_states(org, ns, {prefix + p: "" for p in page})


async def uncovered_of(
    repo: CodeRepo,
    org: str,
    ns: str,
    commit: str,
    paths: list[str],
    *,
    held_to: datetime | None = None,
) -> set[str]:
    """Of `paths`, the files whose live fast-tier row holds bytes a build at `commit` did
    not compile (`_untied`); with `held_to`, a watermark's stamp (`watermark_stamp`), of
    the rows written no later than it (`file_revisions`). When the deployment mirrors the
    entry but this host cannot read `commit` in it (`_mirror_for`, or a read of it fails),
    every row indexed at another commit, which nothing here ties to it: an uploaded batch
    can apply on a host without its commit, and a native pass whose read failed cannot
    tell a row past its build from one behind it (`_mark_stale`, `mark_uncovered`,
    `scip_apply._mark_unlisted`). A later move whose read works ends the marks of the rows
    that hold the build's bytes (`end_tied_marks`). None when no mirror of the entry
    exists: the rows read by their age alone."""
    git_dir = await _mirror_for(org, ns, commit) if paths else None
    if git_dir is None:
        return set()
    with own_write_reads():
        revisions = await repo.file_revisions(org, ns, paths, held_to=held_to)
    if git_dir and (untied := await _untied(git_dir, commit, revisions)) is not None:
        return untied
    return {p for p, (at, _) in revisions.items() if at and not same_commit(at, commit)}


async def end_tied_marks(repo: CodeRepo, org: str, ns: str, tier: str) -> None:
    """Empty each mark of `tier` a build wrote for a row it did not compile
    (`REVISION_MARK` and the build's commit) once the file's row holds the bytes of that
    commit: the change was reverted, or the fast tier indexed those bytes again, so the
    compiler rows the mark stood against describe it. A mark whose commit the mirror
    cannot read stays."""
    with own_write_reads():
        held = await repo.scip_revision_marks(org, ns, tier)
    if ended := sorted(await _tied(repo, org, ns, held)):
        check_held()
        prefix = f"{SCIP_STALE_PREFIX}{tier}:"
        await repo.set_states(org, ns, {prefix + p: "" for p in ended})


async def _tied(repo: CodeRepo, org: str, ns: str, held: dict[str, str]) -> set[str]:
    """Of `held` (path -> the commit of its `REVISION_MARK`), the paths whose fast-tier row
    holds the bytes the build at that commit compiled (`_untied`), by the entry's mirror,
    which spells out an abbreviated one. A path whose commit the mirror cannot read is not
    among them."""
    by_commit: dict[str, list[str]] = {}
    for path, commit in held.items():
        by_commit.setdefault(commit, []).append(path)
    tied: set[str] = set()
    for commit, paths in sorted(by_commit.items()):
        if not _FULL_SHA.fullmatch(commit):
            try:
                _, (commit,) = await _commits_here(org, ns, commit)
            except _unread_mirror():
                continue
        if not commit or not (git_dir := await _mirror_for(org, ns, commit)):
            continue
        with own_write_reads():
            revisions = await repo.file_revisions(org, ns, paths)
        if (untied := await _untied(git_dir, commit, revisions)) is not None:
            tied |= {p for p in revisions if p not in untied}
    return tied


async def settle_file_rows(org: str, ns: str) -> None:
    """Every fast-tier file row of the namespace stamped before now has landed, or can no
    longer land, once this returns: the namespace's file-rows fence (`file_rows_fence`)
    was taken and given up. A held fence raises `FileRowsHeld`. A pass settles them after
    it chose the stamp its watermark gets and before it reads the rows that stamp reads
    current, so those rows are all there to tie (`mark_uncovered`, `restamp_current`)."""
    from server.code.store.index.base import FileRowsHeld, file_rows_fence
    from server.core.lease_writes import FenceUnavailableError
    from server.core.leases import LeaseUnavailable

    try:
        async with file_rows_fence([(org, ns)]):
            pass
    except (FenceUnavailableError, LeaseUnavailable) as e:
        logger.warning("compiler tier: %s waits for its file-rows fence: %s", ns, e)
        raise FileRowsHeld(
            f"the file-rows fence of {quoted_scope(org, ns)} is held: {caller_text(e)}"
        ) from e


async def mark_uncovered(
    repo: CodeRepo,
    org: str,
    ns: str,
    tier: str,
    commit: str,
    *,
    until: datetime,
    held_to: datetime | None = None,
) -> None:
    """Before `tier`'s watermark moves to `commit`, stamped `until`, mark stale each file of
    the tier with compiler rows whose fast-tier row the move reads as current, newer than
    the watermark's stamp and no newer than `until`, and that holds bytes the build did
    not compile (`uncovered_of`): a row the fast tier wrote from a commit past the
    build's, on a host whose mirror is ahead of the build's or before a late batch of an
    older commit applied. A row newer than `until` reads stale by its age, and the next
    move reads it. A mark in force stands, and the marks such a row's bytes no longer earn
    end first (`end_tied_marks`). A row nothing here can tie to `commit`, where the mirror
    cannot be read, is marked too (`uncovered_of`). With `held_to`, the stamp an uploaded
    batch read before its apply
    (`watermark_stamp`), the rows are read from the earlier of it and the watermark's
    stamp, which a pass that found its tier current may have moved past rows since
    (`restamp_current`). The rows are read `MARKS_PAGE` at a time."""
    await end_tied_marks(repo, org, ns, tier)
    key = _WATERMARKS[tier]
    after = ""
    while True:
        with own_write_reads():
            page = await repo.paths_written_after(
                org,
                ns,
                key,
                tier,
                limit=MARKS_PAGE,
                after=after,
                until=until,
                other_than=commit,
                held_to=held_to,
            )
        if uncovered := await uncovered_of(repo, org, ns, commit, page):
            with own_write_reads():
                to_mark = await repo.scip_rowed_paths(org, ns, sorted(uncovered))
                if to_mark:
                    to_mark -= await repo.scip_stale_marks(org, ns, tier, paths=sorted(to_mark))
            if to_mark:
                check_held()
                prefix = f"{SCIP_STALE_PREFIX}{tier}:"
                value = REVISION_MARK + commit
                await repo.set_states(org, ns, {prefix + p: value for p in sorted(to_mark)})
        if len(page) < MARKS_PAGE:
            return
        after = page[-1]


async def move_watermark(
    repo: CodeRepo,
    org: str,
    ns: str,
    tier: str,
    commit: str,
    *,
    stamp: datetime | None = None,
    past: int | None = None,
) -> None:
    """Move `tier`'s watermark to `commit`, stamped `stamp`, or two seconds before this
    call when it is None, after marking the rows the move reads current that hold bytes
    `commit` lacks (`mark_uncovered`). The file rows stamped before the stamp have all
    landed before that read: a caller that passes `stamp` took and gave up the file-rows
    fence after it chose it, and this call does so for the stamp it chooses
    (`settle_file_rows`; a held fence raises `FileRowsHeld`, the watermark unmoved). A
    pass passes `past`, the version of the watermark it read before it built
    (`read_watermark`): the move lands one version past it, and a batch that moved the
    watermark since keeps it. A pass claims its tier's rows before it reads the marks, as
    its first apply does, also when it applied nothing (`claim_tier_rows`), and once the
    watermark moved gives up the key its apply named (`give_pass_apply_up`). The watermark's
    row names that apply beside `commit` (`pass_move_detail`): a pass that stops before the
    give-up leaves a key the next claim reads as moved, and gives up with no mark. A tier
    dated by indexed_at (`INDEXED_AT_TIERS`) claims and moves only: its stamp alone reads a
    row the fast tier wrote for a later commit as stale, as its batch's move does
    (`_publish`)."""
    from server.core.datetimes import naive_utc_now_seconds

    dated = tier in INDEXED_AT_TIERS
    if stamp is None:
        stamp = naive_utc_now_seconds() - CLOCK_MARGIN
        if not dated:
            await settle_file_rows(org, ns)
    await claim_tier_rows(repo, org, ns)
    if not dated:
        await mark_uncovered(repo, org, ns, tier, commit, until=stamp)
    check_held()
    detail = pass_move_detail(org, ns)
    await repo.set_state(
        org, ns, _WATERMARKS[tier], commit, detail=detail, updated_at=stamp, past=past
    )
    await give_pass_apply_up(repo, org, ns)


# How long a full run's watermark move waits after a take of a held file-rows fence: a
# fence an unanswered insert left to expire, or a lease store that did not answer.
# not a setting: the pause between retries of one statement
FULL_MOVE_PAUSE_S = 5.0


class FullMoveHeld(RuntimeError):
    """A full run's index is applied, and its watermark's move found the file-rows fence
    held for longer than a fence lives (`move_after_full_run`): a failure, not a hold, as
    the next pass builds the whole tree again."""


def _full_move_deadline() -> float:
    """Seconds a full run's move takes the file-rows fence again: the lifetime of a fence a
    send left to expire (`lease_writes.lease_ttl_s`), and one wait for it."""
    from server.code.store.index.base import FILE_ROWS_FENCE_WAIT_S
    from server.core import lease_writes, rmt_carry

    return lease_writes.lease_ttl_s(rmt_carry.send_bound_s()) + FILE_ROWS_FENCE_WAIT_S


async def move_after_full_run(
    repo: CodeRepo, org: str, ns: str, tier: str, commit: str, *, past: int | None = None
) -> None:
    """`move_watermark` for a pass that applied the whole tree's index (a C++ full run, a
    Python first run): the next pass would build it again, so the move takes a held
    file-rows fence again, `FULL_MOVE_PAUSE_S` after each take, until the lifetime of a
    fence an unanswered insert left, and one wait more, have passed (`_full_move_deadline`).
    One still held then fails the pass (`FullMoveHeld`) instead of holding it."""
    from server.code.store.index.base import FileRowsHeld

    deadline = time.monotonic() + _full_move_deadline()
    while True:
        try:
            await move_watermark(repo, org, ns, tier, commit, past=past)
            return
        except FileRowsHeld as e:
            if time.monotonic() >= deadline:
                raise FullMoveHeld(
                    f"the full index at {commit[:12]} is applied: {caller_text(e)}"
                ) from e
            logger.warning("compiler tier: %s: the watermark waits for its fence: %s", ns, e)
            await asyncio.sleep(FULL_MOVE_PAUSE_S)


async def _mark_stale(
    repo: Any,
    org: str,
    ns: str,
    tier: str,
    commit: str,
    skipped: set[str],
    refreshed: set[str],
    marked: set[str],
    applied: set[str],
    *,
    restored: set[str],
    late: bool,
    dropped: Collection[str] = (),
) -> None:
    """One `set_states` call over `tier`'s marks only (`SCIP_STALE_PREFIX`), and the rows of
    the files the delta deleted, or compiled to a document with no symbol or edge
    (`dropped`, `SCIP_DROPPED_PREFIX`), at
    `commit`: each skipped file marked at `commit`, as is each file this delta applied
    whose fast-tier row, written no later than the watermark's stamp (`watermark_stamp`,
    read once), holds bytes the build did not compile, or that nothing here can tie to
    `commit` where the mirror cannot be read (`uncovered_of`), and each file it deleted
    whose row holds bytes the build did not compile, its rows kept (`restored`,
    `_restored`); the mark of each other file in
    `refreshed` emptied (this delta applied or deleted it, or the entry no longer keeps it),
    as is the mark of a file the commit holds no file at once its compiler rows are gone too
    (one the previous build deleted, which no apply of this build names again), but by a
    `late` delta, whose commit lacks a file a later build added and marked. `marked` is
    the tier's marks read once by the caller (`apply_delta`), before the rounds ran. Another
    tier's marks are never read or written, so tiers applying side by side keep both."""
    # the rows newer than the watermark this build moves are read when it moves
    # (`mark_uncovered`), up to the stamp it writes: past it they read stale by age. A
    # tier dated by indexed_at ties none: its stamp reads them (`INDEXED_AT_TIERS`)
    applied = set() if tier in INDEXED_AT_TIERS else applied - skipped
    held_to = await watermark_stamp(repo, org, ns, tier) if applied else None
    uncovered = await uncovered_of(repo, org, ns, commit, sorted(applied), held_to=held_to)
    uncovered |= restored
    refreshed -= skipped | uncovered
    prefix = f"{SCIP_STALE_PREFIX}{tier}:"
    # a late delta's commit lacks a file a later build added, whose mark that build wrote
    unrowed = set() if late else marked - refreshed - skipped - uncovered
    gone = await _gone_at(org, ns, commit, unrowed)
    if gone:
        # a file the commit lacks keeps its mark while its compiler rows stand: a late
        # batch of an older commit, before the file was added, tombstones none of them
        gone -= await repo.scip_rowed_paths(org, ns, sorted(gone))
    rows = {prefix + p: commit for p in sorted(skipped)}
    rows.update({prefix + p: REVISION_MARK + commit for p in sorted(uncovered)})
    rows.update({prefix + p: "" for p in sorted((marked & refreshed) | gone)})
    rows.update({f"{SCIP_DROPPED_PREFIX}{tier}:{p}": commit for p in sorted(dropped)})
    if rows:
        check_held()
        await repo.set_states(org, ns, rows)


async def _with_rows_to_retire(
    repo: Any, org: str, ns: str, batch: list[ScipFile], marked: set[str]
) -> tuple[list[ScipFile], set[str]]:
    """`batch` without its deleted paths that hold no compiler row (`scip_rowed_paths`)
    and no mark of the tier (`marked`): they have nothing to retire. A rebuild lists every
    tracked file its build leaves out, most of them never built. Also those paths, which
    the build deleted all the same (`SCIP_DROPPED_PREFIX`)."""
    gone = [f.path for f in batch if f.deleted and f.path not in marked]
    if not gone:
        return batch, set()
    unrowed = set(gone) - set(await repo.scip_rowed_paths(org, ns, gone))
    return [f for f in batch if not (f.deleted and f.path in unrowed)], unrowed


def _rowless(files: list[ScipFile]) -> set[str]:
    """The paths of `files`, as an apply left them, their held edges settled
    (`_settle_held_edges`) and their calls on declaration lines dropped (`_diff_edges`),
    that hold no row of the build: each deleted one, and each whose document holds no
    symbol or edge, whether or not the file held rows. A retirement is no record of the
    build where the file's last row moved to another file: a merge of the table can leave
    that file's row as the key's only one."""
    return {f.path for f in files if f.deleted or not (f.symbols or f.edges)}


async def _apply_files(
    repo: Any,
    org: str,
    ns: str,
    commit: str,
    files: list[ScipFile],
    stats: ScipApplyStats,
    *,
    newest: int,
) -> int:
    """One round of files: one read and insert per table where the store has the round
    reads, else file by file. Returns the newest version the apply has read or written:
    the next round's `newest` (`_apply_round`)."""
    # A pass that lost its workers' lease writes no further round.
    pass_context.check_stop()
    stats.edges_dropped_unresolved += sum((await _settle_held_edges(repo, org, ns, files)).values())
    if _has_round_reads(repo):
        return await _apply_round(repo, org, ns, commit, files, stats, newest=newest)
    for f in files:
        pass_context.check_stop()
        await _apply_file(repo, org, ns, commit, f, stats)
        stats.files += 1
    return newest


async def _agreeing(
    repo: Any, org: str, ns: str, commit: str, files: list[ScipFile], stats: ScipApplyStats
) -> set[str]:
    """Of `files`, a late delta's that a later build wrote (`_written_past`), the paths whose
    rows the delta would leave as they are: the two builds agree on them, so the delta
    applies them, writing nothing, and leaves the rest. `stats` counts each of them, and
    the edges the delta drops of it, as any delta's apply of a file does. The files are
    read in one round's reads where the store has them."""
    unresolved = await _settle_held_edges(repo, org, ns, files)
    with own_write_reads():
        reads = await _round_reads(repo, org, ns, files) if _has_round_reads(repo) else {}
    same: set[str] = set()
    for f in files:
        sink, counted = _RoundSink(), ScipApplyStats()
        with own_write_reads():
            await _apply_file(
                repo,
                org,
                ns,
                commit,
                f,
                counted,
                **reads.get(f.path, {}),
                sink=sink,
                restamp=False,
            )
        if not (sink.symbols or sink.edges):
            same.add(f.path)
            stats.files += 1
            stats.edges_dropped_unresolved += unresolved.get(f.path, 0)
            stats.edges_dropped_declarations += counted.edges_dropped_declarations
    return same


def _target_key(edge: ScipEdge) -> tuple[str, str]:
    return edge.to_qualified_name, symbol_id(edge.to_qualified_name, edge.to_signature)


async def _settle_held_edges(repo: Any, org: str, ns: str, files: list[ScipFile]) -> dict[str, int]:
    """The edges a round holds on their target's kind (`ScipFile.held_edges`): one read of
    the targets' stored compiler-tier kinds, those this apply wrote a moment ago included,
    then the edge joins its file's `edges` when its target is a function. A target the store
    does not hold, or holds as anything else, takes its edge with it, as a full pass writes
    no edge to it: path -> how many of the file's it took."""
    keys = sorted({_target_key(e) for f in files for e in f.held_edges})
    if not keys:
        return {}
    with own_write_reads():
        kinds = await repo.scip_kinds_for_keys(org, ns, keys)
    taken: dict[str, int] = {}
    for f in files:
        kept = [e for e in f.held_edges if kinds.get(_target_key(e)) == "function"]
        taken[f.path] = taken.get(f.path, 0) + len(f.held_edges) - len(kept)
        f.edges = [*f.edges, *kept]
        f.held_edges = []
    return taken


async def _publish(repo: Any, table: str, rows: list[dict[str, Any]]) -> None:
    """Insert index rows, unless the writer lost its entry lease or its tier's rows lease
    (`check_held`)."""
    check_held()
    await repo.insert_rows(table, rows)


async def _round_reads(
    repo: Any, org: str, ns: str, files: list[ScipFile]
) -> dict[str, dict[str, Any]]:
    """Each path's live rows, newest row and spans for `_apply_file`, from one read per kind
    for every path of `files`."""
    paths = sorted({f.path for f in files})
    symbols = await repo.live_symbols_for_paths(org, ns, paths, "scip")
    edges = await repo.live_edges_for_paths(org, ns, paths, "scip")
    last = await repo.scip_last_rows(org, ns, paths)
    spans_by_path = await repo.chunk_spans_for_paths(org, ns, paths)
    # The parser tier's function spans, one more read a round
    fast_symbols = await repo.live_symbols_for_paths(org, ns, paths, "treesitter")
    return {
        p: {
            "existing": symbols.get(p, []),
            "existing_edges": edges.get(p, []),
            "last": last.get(p),
            "spans": [
                (str(r["kind"]), int(r["start_line"]), int(r["end_line"]))
                for r in spans_by_path.get(p, [])
            ],
            "fn_symbol_spans": _function_symbol_spans(fast_symbols.get(p, [])),
        }
        for p in paths
    }


async def _apply_round(
    repo: Any,
    org: str,
    ns: str,
    commit: str,
    files: list[ScipFile],
    stats: ScipApplyStats,
    *,
    newest: int = 0,
) -> int:
    """One round: the five reads once for every path, the per-file
    key-diff unchanged, the rows of the round in one insert per table. The reads see the
    rows the apply's earlier rounds wrote: a symbol one of them moved to a file reads at
    that file, and the round of the file it left retires none. Each row the round writes is
    newer than every row its paths hold, and than `newest`, which the caller takes from the
    namespace's symbols before the first round (`scip_newest_symbol`) and from each round
    for the next: a symbol moved between files of two rounds has one key and a row of each,
    whose writer's clock may run ahead of this one's. Returns a version past every one it
    took."""
    with own_write_reads():
        reads = await _round_reads(repo, org, ns, files)
    newest = max([newest, *(r["last"].version for r in reads.values() if r["last"])])
    versions = versions_past(newest)
    sink = _RoundSink()
    for f in files:
        await _apply_file(
            repo, org, ns, commit, f, stats, **reads[f.path], sink=sink, versions=versions
        )
        stats.files += 1
    # A symbol the round moves from one of its files to another: the key holds no path, so
    # the retirement, built after the other file's row where that file comes first, would
    # take the newer version and retire the moved row.
    written = {_symbol_key(r) for r in sink.symbols if r.get("tombstoned_at") is None}
    symbols = [
        r for r in sink.symbols if r.get("tombstoned_at") is None or _symbol_key(r) not in written
    ]
    stats.symbols_tombstoned -= len(sink.symbols) - len(symbols)
    if symbols:
        await _publish(repo, "code_symbols", symbols)
    if sink.edges:
        await _publish(repo, "code_edges", sink.edges)
    return next(versions)


def _symbol_key(row: dict[str, Any]) -> tuple[str, str]:
    return str(row["qualified_name"]), str(row["symbol_id"])


def _symbol_metadata(symbol: ScipSymbol) -> dict[str, Any]:
    """Serving fields; the raw producer token changes only when the row is rewritten."""
    return {
        "name": symbol.name or symbol.qualified_name.split("::")[-1],
        "kind": symbol.kind,
        "signature": symbol.signature,
        "decl_paths": list(symbol.decl_paths),
        "doc_comment": symbol.doc[:2000],
    }


async def _apply_file(
    repo: CodeRepo,
    org: str,
    ns: str,
    commit: str,
    f: ScipFile,
    stats: ScipApplyStats,
    *,
    existing: list[dict[str, Any]] | None = None,
    existing_edges: list[dict[str, Any]] | None = None,
    spans: list[tuple[str, int, int]] | None = None,
    fn_symbol_spans: list[tuple[int, int]] | None = None,
    last: LastRow | None = None,
    sink: _RoundSink | None = None,
    versions: Iterator[int] | None = None,
    restamp: bool = True,
) -> None:
    """One file's key-diff. Alone it reads its own live rows and inserts;
    inside a round (`_apply_round`) the live rows, chunk spans and newest row (`last`) come
    in and the rows go to `sink` for the round's insert, each under the next of `versions`.
    With `restamp`, a file whose rows are all unchanged, but for symbols it retires, writes
    one of them again at `commit`, unless `last` is a row of `commit`."""
    # ---- symbols ---------------------------------------------------------
    if existing is None:
        existing = await repo.live_symbols_for_path(org, ns, f.path, "scip")
    existing_keys = {(str(r["qualified_name"]), str(r["symbol_id"])): r for r in existing}
    new_keys: set[tuple[str, str]] = set()
    sym_rows = []
    # the first symbol whose row the build keeps, and its id
    kept: tuple[ScipSymbol, str] | None = None
    if not f.deleted:
        for s in f.symbols:
            sid = symbol_id(s.qualified_name, s.signature)
            key = (s.qualified_name, sid)
            if key in new_keys:
                continue
            new_keys.add(key)
            live = existing_keys.get(key)
            metadata = _symbol_metadata(s)
            if live is not None and (
                int(live.get("start_line") or 0) == int(s.line_start)
                and int(live.get("end_line") or 0) == int(s.line_end)
                and all(live.get(field) == value for field, value in metadata.items())
            ):
                kept = kept or (s, sid)
                continue
            # new symbol, the same symbol at a new line (an edit above it), or the same
            # symbol under a new kind (the id is name|signature, so a converter that
            # re-reads `const` as `function` changes nothing the key sees): write the
            # fresh row; same key + higher version replaces under FINAL
            sym_rows.append(_symbol_row(org, ns, commit, f.path, s, sid))
    # a retirement is this build's row of the key, at its commit: a late delta reads it as
    # a later build's (`_written_past`)
    tombstones = [
        CodeRepo.tombstone_of("code_symbols", row) | {"indexed_commit": commit}
        for key, row in existing_keys.items()
        if key not in new_keys
    ]
    stats.symbols_new += len(sym_rows)
    stats.symbols_tombstoned += len(tombstones)
    edge_rows, kept_edge = await _diff_edges(
        repo,
        org,
        ns,
        commit,
        f,
        stats,
        existing_edges,
        spans,
        fn_symbol_spans=fn_symbol_spans,
    )
    at_commit = last is not None and last.commit == commit and not last.retired
    if restamp and not (sym_rows or edge_rows or at_commit):
        # A file the build found unchanged gets one of its rows again at the build's commit,
        # unless its newest holds it already: a late delta of an older commit then reads the
        # file as this build's (`_written_past`), and its answers, which may differ, do not
        # replace this one's. An older row at the commit is no such row, as the entry may
        # have left the commit for another and come back. Nor is a symbol's retirement: its
        # key holds no path, so where the build moved the symbol to another file, a merge
        # keeps that file's row of the key in its place.
        if kept is not None:
            sym_rows.append(_symbol_row(org, ns, commit, f.path, *kept))
        elif kept_edge is not None:
            edge_rows.append(_edge_row(org, ns, commit, f.path, *kept_edge))
    if versions is not None:  # the row written again takes the last, the file's newest
        for row in (*tombstones, *sym_rows, *edge_rows):
            row["version"] = next(versions)
    if sink is not None:
        sink.symbols.extend(sym_rows + tombstones)
        sink.edges.extend(edge_rows)
    else:
        await _publish(repo, "code_symbols", sym_rows + tombstones)
        await _publish(repo, "code_edges", edge_rows)


def _symbol_row(
    org: str, ns: str, commit: str, path: str, s: ScipSymbol, sid: str
) -> dict[str, Any]:
    return build_row(
        "code_symbols",
        org=org,
        namespace=ns,
        tier="scip",
        qualified_name=s.qualified_name,
        symbol_id=sid,
        **_symbol_metadata(s),
        path=path,
        start_line=s.line_start,
        end_line=s.line_end,
        scip_symbol=s.scip_symbol,
        indexed_commit=commit,
    )


# an edge of a delta whose live row the build keeps, its two symbol ids and its call ranges
_KeptEdge = tuple[ScipEdge, str, str, list[tuple[int, int]]]


def _edge_row(
    org: str,
    ns: str,
    commit: str,
    path: str,
    e: ScipEdge,
    fid: str,
    tid: str,
    ranges: list[tuple[int, int]],
) -> dict[str, Any]:
    return build_row(
        "code_edges",
        org=org,
        namespace=ns,
        tier="scip",
        edge_kind=e.edge_kind,
        to_symbol_id=tid,
        from_symbol_id=fid,
        path=path,
        line=e.line,
        from_qualified_name=e.from_qualified_name,
        to_qualified_name=e.to_qualified_name,
        confidence=float(e.confidence),
        site_ranges=ranges,
        indexed_commit=commit,
    )


async def _diff_edges(
    repo: Any,
    org: str,
    ns: str,
    commit: str,
    f: ScipFile,
    stats: ScipApplyStats,
    existing_edges: list[dict[str, Any]] | None,
    spans: list[tuple[str, int, int]] | None,
    fn_symbol_spans: list[tuple[int, int]] | None = None,
) -> tuple[list[dict[str, Any]], _KeptEdge | None]:
    """The edge rows a file writes — fresh edges, declaration lines dropped —
    plus the tombstones of live edges the delta no longer holds, and the first edge whose
    live row it keeps (`_apply_file`).
    Reads the live edges and chunk spans itself unless the round handed them in. The
    dropped calls leave `f.edges`: a file they leave with no symbol or edge holds no row
    of the build (`_rowless`)."""
    if existing_edges is None:
        existing_edges = await repo.live_edges_for_path(org, ns, f.path, "scip")
    existing_edge_keys: dict[tuple[str, str, str, str, int], dict[str, Any]] = {
        (
            str(r["edge_kind"]),
            str(r["from_symbol_id"]),
            str(r["to_symbol_id"]),
            str(r["path"]),
            int(r["line"]),
        ): r
        for r in existing_edges
    }
    grouped: dict[tuple[str, str, str, str, int], ScipEdge] = {}
    extra: dict[tuple[str, str, str, str, int], set[tuple[int, int]]] = {}
    edge_rows = []
    kept: _KeptEdge | None = None
    is_declaration_line = None
    if not f.deleted and f.edges:
        is_declaration_line = (
            _declaration_line_test_from_spans(spans, fn_symbol_spans or [])
            if spans is not None
            else await _declaration_line_test(repo, org, ns, f.path)
        )
    if is_declaration_line is not None:
        # Only a CALL on a declaration line is the false edge this test exists for;
        # an `inherits` edge sits on the class line and a `uses_type` from an
        # interface's field on the interface's, by definition
        edges = [e for e in f.edges if not (e.edge_kind == "calls" and is_declaration_line(e.line))]
        stats.edges_dropped_declarations += len(f.edges) - len(edges)
        f.edges = edges
    if not f.deleted:
        for e in f.edges:
            fid = symbol_id(e.from_qualified_name, e.from_signature)
            tid = symbol_id(e.to_qualified_name, e.to_signature)
            ekey = (str(e.edge_kind), fid, tid, f.path, e.line)
            if ekey in grouped:
                if e.site_ranges:
                    extra.setdefault(ekey, set()).update(e.site_ranges)
                continue
            grouped[ekey] = e
        for ekey, e in grouped.items():
            _, fid, tid, _, _ = ekey
            ranges = e.site_ranges
            if ekey in extra:
                ranges = sorted(extra[ekey].union(ranges))
            live = existing_edge_keys.get(ekey)
            # Adding an overload can lower a factory call's confidence at the same site.
            if (
                live is not None
                and live.get("site_ranges", []) == ranges
                and float32(live["confidence"]) == float32(e.confidence)
            ):
                kept = kept or (e, fid, tid, ranges)
                continue
            edge_rows.append(_edge_row(org, ns, commit, f.path, e, fid, tid, ranges))
    edge_tombstones = [
        CodeRepo.tombstone_of("code_edges", row) | {"indexed_commit": commit}
        for ekey, row in existing_edge_keys.items()
        if ekey not in grouped
    ]
    stats.edges_new += len(edge_rows)
    stats.edges_tombstoned += len(edge_tombstones)
    return edge_rows + edge_tombstones, kept
