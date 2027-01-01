"""Dependents re-resolution and closure repair for the fast tier.

Edges are derived per path when THAT path changes. The name table they
resolve against is repo-wide, so a commit that adds, removes or re-signs a
symbol in one file silently changes the right answer for every untouched
file that names it: an edge into a tombstoned target outlives it (an empty
blast radius reads as safe), a site declined for lack of a definition stays
declined after one appears, an `ambiguous` count goes stale. This module
closes that hole per commit, bounded:

    dependents set   untouched paths whose edges or declined sites depend on
                     what this commit changed —
                     (a) live declined sites naming a symbol added or removed,
                     (b) live edges into a symbol tombstoned this commit,
                     (c) imports whose re-exports, module declarations or method
                         modifiers can change without a symbol change,
                     (d) live repo-wide (0.6) edges into a name that now has
                         several definitions — they must fall back to a miss.
                     The commit's own paths qualify too:
                     touched files are derived in sequence against a name
                     table the same commit is still changing.
                     Capped per commit; the overflow waits in code_index_state
                     as paths in `dependents_pending` or reverse lookups in
                     `dependents_scans`. A step whose lookups do not fit that
                     record starts a lap over every live path instead
                     (`dependents_rederive`). Each ingest pass drains them,
                     before its walk.
    re-extraction    ingest_file(edges_only=True) at the same commit: content
                     unchanged, so chunks/symbols/file row are untouched and
                     only edges + declined sites are re-derived and key-diffed
                     (an unchanged edge is never re-inserted).
    closure repair   a bare name added this commit that now has exactly ONE
                     live definition binds its live `unresolved` sites at 0.6
                     directly from the rows — no parse — under the extractor's
                     own rule-3 candidate filter (edges_treesitter.
                     candidates_for_call), so the next full ingest of the
                     site's file agrees. Several definitions leave the site
                     declined; its count is refreshed by (a).

All CH I/O goes through CodeRepo; the derivation is pure so the fixtures in
tests/unit/test_code_ingest_dependents.py exercise it without a database.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from uuid import uuid4

from server.code.app.index.dependent_pages import PAGE_PATHS, PYTHON_EXTS, Page, Scan, first_pages
from server.code.app.index.newer_content import newer_paths
from server.code.domain.extract import rust_calls
from server.code.domain.extract.edges_treesitter import (
    REPO_WIDE_CONFIDENCE,
    candidates_for_call,
)
from server.code.domain.extract.jvm_imports import java_binding_path
from server.code.domain.extract.lang_typescript import IMPORT_EXTS
from server.code.domain.index.compiler_tiers import state_value
from server.code.domain.index.state import (
    DEPENDENTS_OWED_KEY,
    DEPENDENTS_PENDING_KEY,
    DEPENDENTS_REDERIVE_KEY,
    DEPENDENTS_SCANS_KEY,
    IndexState,
)
from server.code.store.index import CodeRepo, build_row
from server.core import leases
from server.core.ch import own_write_reads

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping

    from server.code.app.index.denylist import Denylist
    from server.code.app.unit_risk import CallerMove

logger = logging.getLogger("loom.code_index.dependents")

_BINDING_EXTS = (*PYTHON_EXTS, *IMPORT_EXTS)

PENDING_KEY = DEPENDENTS_PENDING_KEY
# Bound the detail every namespace state reader can receive. A step whose lookups do not fit
# starts a lap over every live path instead (`_start_lap`).
_SCAN_BYTES = 2 * 1024 * 1024
# A lap's progress (`Lap`), in a row of its own: the scan record's writers in the previous
# build rewrite that record whole with the fields they know.
REDERIVE_KEY = DEPENDENTS_REDERIVE_KEY
# The reconcile's record of the symbols its writers are about to change (path ->
# `[name, symbol_id]` pairs as they were before the write), kept until the dependents
# step over them has run. Once a write lands its path is no longer stale, so this record
# is all that tells the next reconcile the step is still owed. It has its own row: the
# queue's writers, this build's and the previous one's, rewrite `PENDING_KEY` whole from
# what they read before they worked.
OWED_KEY = DEPENDENTS_OWED_KEY


@dataclass(frozen=True)
class Lap:
    """A re-derive of every live path's edges, in path order, which a step starts when the
    scan record cannot hold its lookups (`REDERIVE_KEY`). Before it wraps it reads past
    `after` to the last path; it then wraps to the first path when `until` is set and reads
    up to `until`, where it ends. `head` is the revision of the step that last started or
    widened it, `since` when it began. `lookup_next` says which an empty path queue stages
    next while lookups are saved too: a lookup's page, or the lap's."""

    head: str
    since: int
    after: str = ""
    until: str = ""
    wrapped: bool = False
    lookup_next: bool = False


@dataclass
class CommitDelta:
    """What one commit changed in the name table, gathered from the
    FileIngestStats of its touched files (added names, removed names,
    tombstoned ids) and the paths whose module bindings may have changed."""

    touched_paths: set[str] = field(default_factory=set)
    names_added: set[str] = field(default_factory=set)
    names_removed: set[str] = field(default_factory=set)
    symbols_tombstoned: set[str] = field(default_factory=set)

    @classmethod
    def from_stats(cls, stats: list[Any], touched_paths: set[str]) -> CommitDelta:
        d = cls(touched_paths=set(touched_paths))
        for s in stats:
            if s is None:
                continue
            d.names_added.update(n for n in getattr(s, "symbol_names_added", ()) if n)
            d.names_removed.update(n for n in getattr(s, "symbol_names_removed", ()) if n)
            d.symbols_tombstoned.update(i for i in getattr(s, "symbols_tombstoned_ids", ()) if i)
        return d

    @property
    def empty(self) -> bool:
        return not (self.names_added or self.names_removed or self.symbols_tombstoned)

    @property
    def binding_paths(self) -> list[str]:
        paths = {p for p in self.touched_paths if p.endswith(_BINDING_EXTS)}
        paths.update(owner for p in self.touched_paths if (owner := java_binding_path(p)))
        paths.update(owner for p in self.touched_paths for owner in rust_calls.binding_paths(p))
        return sorted(paths)


@dataclass
class ClosureRepairResult:
    names: int = 0  # added names considered (after the cap)
    names_unique: int = 0  # of those, exactly one live definition repo-wide
    sites_read: int = 0  # live declined rows read for the commit's names
    resolved: int = 0  # unresolved sites bound at 0.6 (edge + miss tombstone)
    left_declined: int = 0  # unresolved sites whose name has several definitions
    truncated: bool = False  # more added names than the cap
    ms: int = 0


@dataclass
class DependentsResult:
    candidates: int = 0  # distinct dependent paths before the cap
    reingested: int = 0
    skipped: int = 0  # not at this commit / not indexable
    queued: int = 0  # overflow written to dependents_pending this commit
    enqueued: bool = False  # the overflow was merged into the queue; pending_total is its size
    pending_total: int = 0  # size of the queue after this commit
    scans: int = 0  # saved lookups and retries, and the lap if one runs (`_queued`)
    edges_new: int = 0
    edges_tombstoned: int = 0
    misses_new: int = 0
    misses_tombstoned: int = 0
    misses_refreshed: int = 0  # verdict rewritten under the same site key
    kept_newer: int = 0  # paths a newer commit wrote, queued for the drain (`newer_content`)
    errors: int = 0
    deferred_paths: list[str] = field(default_factory=list)
    failed_paths: list[str] = field(default_factory=list)
    by_source: dict[str, int] = field(default_factory=dict)  # a/b/c/d -> paths
    ms: int = 0
    # the re-extracted files' edge moves, for the commit's risk refresh
    caller_moves: list[CallerMove] = field(default_factory=list)
    call_sources: list[str] = field(default_factory=list)

    @property
    def retry_paths(self) -> list[str]:
        return self.deferred_paths + self.failed_paths


def plan_closure_repair(
    misses: list[dict[str, Any]],
    name_table: dict[str, list[tuple[str, str, str]]],
    names_added: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """(resolvable miss rows, their edge targets as (symbol_id, qname) dicts,
    count left declined). Pure: rule 3 of the extractor applied to stored
    rows — an `unresolved` site of an ADDED name resolves iff its
    qualification-filtered candidate set has exactly one member. A group of
    several calls needs the parser to check each qualifier."""
    resolvable: list[dict[str, Any]] = []
    targets: list[dict[str, Any]] = []
    left = 0
    for m in misses:
        name = str(m.get("callee_name") or "")
        if name not in names_added or str(m.get("disposition") or "") != "unresolved":
            continue
        # Only one spelling survives on the row. Other calls on the line
        # can have the same leaf name and a different qualifier.
        if len(m.get("site_ranges") or ()) > 1:
            left += 1
            continue
        cands = candidates_for_call(name_table, str(m.get("call_text") or name), name)
        if len(cands) == 1:
            resolvable.append(m)
            targets.append({"symbol_id": cands[0][0], "qualified_name": cands[0][1]})
        elif cands:
            left += 1
    return resolvable, targets, left


def derive_dependents(
    delta: CommitDelta,
    *,
    miss_paths: list[str],
    tombstoned_edge_paths: list[str],
    binding_paths: list[str],
    ambiguous_edge_paths: list[str],
) -> tuple[list[str], dict[str, int]]:
    """Union of the sources, sorted so a cap is deterministic;
    per-source counts for the log line.

    Include touched callers because the same commit may add their definitions
    after the caller was ingested. An import edge can also qualify after a
    body-only edit, even if resolving it again leaves the same target."""
    src = {
        "a_declined_sites": set(miss_paths),
        "b_tombstoned_targets": set(tombstoned_edge_paths),
        "c_module_bindings": set(binding_paths),
        "d_now_ambiguous": set(ambiguous_edge_paths),
    }
    union: set[str] = set()
    for s in src.values():
        union |= s
    return sorted(union), {k: len(v) for k, v in src.items()}


def split_by_cap(paths: list[str], cap: int) -> tuple[list[str], list[str]]:
    cap = max(0, int(cap))
    return paths[:cap], paths[cap:]


# ---------------------------------------------------------------------------
# pending queue (code_index_state key `dependents_pending`)
# ---------------------------------------------------------------------------


async def read_pending(repo: Any, org: str, ns: str) -> tuple[list[str], dict[str, Any]]:
    with own_write_reads():
        state = await repo.all_state(org, ns)
    detail = json.loads(str((state.get(PENDING_KEY) or {}).get("detail") or "{}"))
    scans = json.loads(str((state.get(DEPENDENTS_SCANS_KEY) or {}).get("detail") or "{}"))
    detail["scans"] = [
        Scan(kind, tuple(keys), after) for kind, keys, after in scans.get("scans", [])
    ]
    # A previous build's record can hold a checkpoint (`resume`) beside its lookups. The
    # lookups drain as they are, every rewrite of the record leaves the checkpoint out, and
    # `settle_owed` drops it once no step is owed.
    detail["since"] = scans.get("since")
    detail["resume"] = scans.get("resume")
    detail["rederive"] = lap_in(state)
    paths = [str(p) for p in (detail.get("paths") or []) if p]
    return paths, detail


def lap_in(state: Mapping[str, Any]) -> Lap | None:
    """The lap a namespace's state rows (`all_state`) hold, or None when none runs."""
    row = state.get(REDERIVE_KEY) or {}
    if str(row.get("value") or "") in ("", "0"):
        return None
    try:
        data = dict(json.loads(str(row.get("detail") or "{}")))
    except ValueError:
        data = {}  # a whole lap from the first path reads every path the row could hold
    return Lap(
        head=str(data.get("head") or ""),
        since=int(data.get("since") or 0),
        after=str(data.get("after") or ""),
        until=str(data.get("until") or ""),
        wrapped=bool(data.get("wrapped")),
        lookup_next=bool(data.get("lookup_next")),
    )


def _queued(detail: dict[str, Any]) -> int:
    """The saved lookups and retries in `detail` (`read_pending`), and the lap if one
    runs."""
    return len(detail["scans"]) + (detail["rederive"] is not None)


def _reserve(scan: Scan) -> int:
    # A cursor can advance to a longer path. Retry lists only shrink.
    return 0 if scan.kind == "retry" else max(0, 4096 - len(json.dumps(scan.after)))


def _scan_cost(scan: Scan) -> int:
    return len(json.dumps((scan.kind, scan.keys, scan.after))) + 2 + _reserve(scan)


def _earliest(scans: list[Scan]) -> list[Scan]:
    """One cursor per target set, in the place of the first: the one furthest back, since
    the later one would skip the paths between them. A drain that splits a lookup for the
    ceiling can save its readable targets as a set another cursor already holds."""
    kept: dict[tuple[str, tuple[str, ...]], Scan] = {}
    for scan in scans:
        key = scan.kind, scan.keys
        if key not in kept or scan.after < kept[key].after:
            kept[key] = scan
    return list(kept.values())


def _admit_scans(
    detail: dict[str, Any], pages: list[Page], unqueued: set[str]
) -> list[Scan] | None:
    """The record's cursors with the step's lookups saved beside them, or None when the
    record has no room for all of them."""
    cursors = {(scan.kind, scan.keys): scan for scan in detail["scans"]}
    # Reserve 64 KiB of the 2 MiB record for failed paths. Even a small
    # record needs room for the timestamp.
    used = max(160, _SCAN_BYTES // 32) + sum(_scan_cost(scan) for scan in cursors.values())
    for page in pages:
        scan = page.resume(unqueued)
        if scan is None:
            continue
        key = scan.kind, scan.keys
        previous = cursors.get(key)
        # A second edit can invalidate an earlier path again.
        if previous is not None and previous.after <= scan.after:
            continue
        used += _scan_cost(scan) - (_scan_cost(previous) if previous else 0)
        if used > _SCAN_BYTES:
            return None
        cursors[key] = scan
    return list(cursors.values())


async def _start_lap(repo: Any, org: str, ns: str, head: str, lap: Lap | None) -> None:
    """Start a lap for the step at `head`, or widen the running `lap` to one whole lap from
    where it is: every live path then has its edges re-derived after the step's writes, and
    a lap that steps keep widening still reaches each path once a lap."""
    at = lap.after if lap else ""
    logger.info(
        "code_ingest: dependents of %s in %s/%s do not fit their record: a lap re-derives "
        "every live path from %r",
        head[:12],
        org,
        ns,
        at,
    )
    started = Lap(
        head=head,
        since=lap.since if lap else int(time.time()),
        after=at,
        until=at,
        lookup_next=lap.lookup_next if lap else False,
    )
    await _write_lap(repo, org, ns, started)


async def _write_lap(repo: Any, org: str, ns: str, lap: Lap | None) -> None:
    """Rewrite the lap's row; None clears it."""
    if lap is None:
        await repo.rewrite_state(org, ns, REDERIVE_KEY, "", detail="")
        return
    await repo.rewrite_state(org, ns, REDERIVE_KEY, "1", detail=json.dumps(asdict(lap)))


async def _write_scans(
    repo: Any,
    org: str,
    ns: str,
    scans: list[Scan],
    since: int | None,
) -> None:
    # Older workers replace PENDING_KEY whole. Their drains leave this row alone.
    detail = json.dumps(
        {
            "since": (since or int(time.time())) if scans else None,
            "scans": [(scan.kind, scan.keys, scan.after) for scan in scans],
        }
    )
    reserve = sum(_reserve(scan) for scan in scans)
    if len(detail) + reserve > _SCAN_BYTES:  # json.dumps escapes non-ASCII
        raise RuntimeError("dependents scan record write passes its size limit")
    await repo.rewrite_state(org, ns, DEPENDENTS_SCANS_KEY, str(len(scans)), detail=detail)


async def write_pending(
    repo: Any,
    org: str,
    ns: str,
    paths: list[str],
    *,
    head: str,
    dropped_total: int = 0,
) -> None:
    await repo.set_state(
        org,
        ns,
        PENDING_KEY,
        str(len(paths)),
        detail=json.dumps(
            {
                "batch": uuid4().hex,
                "at": int(time.time()),
                "head": head[:12],
                "paths": paths,
                "dropped_total": int(dropped_total),
            }
        ),
    )


async def read_owed(repo: Any, org: str, ns: str) -> dict[str, Any]:
    """The reconcile's record of owed dependents (`OWED_KEY`): path -> the
    `[name, symbol_id]` pairs it had before the write the step is owed for."""
    return (await read_owed_record(repo, org, ns))[0]


async def read_owed_record(repo: Any, org: str, ns: str) -> tuple[dict[str, Any], str]:
    """The record (`read_owed`) and the revision whose writes it holds (`owed_revision`)."""
    state = await repo.all_state(org, ns)
    return owed_in(state), owed_revision(state)


def owed_in(state: Mapping[str, Any]) -> dict[str, Any]:
    """The owed-dependents record in a namespace's state rows (`all_state`)."""
    return dict(_owed_detail(state).get("paths") or {})


def owed_revision(state: Mapping[str, Any]) -> str:
    """The revision that wrote the paths. An empty value means the indexed head."""
    return str(_owed_detail(state).get("sha") or "")


def owed_head(state: IndexState, head: str = "") -> str:
    """The revision a retry of the owed step runs at: the record's, or the indexed head for
    a record without one, so a retry matches the commit walk even after the mirror moved
    on. `head` before the first index, which the status passes as ""."""
    return owed_revision(state) or state_value(state, "git_head") or head


def _owed_detail(state: Mapping[str, Any]) -> dict[str, Any]:
    row = state.get(OWED_KEY) or {}
    try:
        return dict(json.loads(str(row.get("detail") or "{}")))
    except ValueError:
        return {}


async def owe(repo: Any, org: str, ns: str, owed: Mapping[str, Any], *, sha: str = "") -> None:
    """Add `owed` to the reconcile's record (`OWED_KEY`), the writes about to land at
    `sha` ("" for the head the index holds). A path the row already owes keeps the
    record it has, which is older (a reconcile left it behind, or another one is running
    past a stale lease), and a record that owes anything keeps its revision."""
    await _rewrite_owed(repo, org, ns, lambda record: {**owed, **record}, sha=sha)


async def settle_owed(repo: Any, org: str, ns: str, resolved: Mapping[str, Any]) -> None:
    """Drop from the record the paths whose dependents step has run over `resolved`. A
    path the row owes under another record stays for the reconcile that wrote it. Once no
    path is owed, a checkpoint the previous build left in the scan record goes too: a step
    that reads every lookup whole completes without rewriting the record, and that build
    would skip the lookups the checkpoint lists in a later step at the same revision over
    the same paths."""
    record, state = await _rewrite_owed(
        repo,
        org,
        ns,
        lambda record: {p: keys for p, keys in record.items() if resolved.get(p) != keys},
    )
    scans = json.loads(str((state.get(DEPENDENTS_SCANS_KEY) or {}).get("detail") or "{}"))
    if not record and scans.get("resume"):
        async with _record_claim(org, ns, PENDING_KEY):
            _paths, detail = await read_pending(repo, org, ns)
            if detail["resume"]:
                await _write_scans(repo, org, ns, detail["scans"], detail["since"])


@asynccontextmanager
async def _record_claim(org: str, ns: str, key: str) -> AsyncIterator[None]:
    """Serialize each record's read and rewrite across manual heals and workers.
    Queue writers also hold the queue claim while advancing its cursors."""
    name = f"code.{key}/{quote(org, safe='')}/{quote(ns, safe='')}"
    async with leases.holding(name, ttl_s=30, wait_s=10) as held:
        if not held:
            raise leases.LeaseBusy(name)
        yield


async def _rewrite_owed(
    repo: Any,
    org: str,
    ns: str,
    change: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    sha: str = "",
) -> tuple[dict[str, Any], Mapping[str, Any]]:
    """Rewrite the record; returns it and the state rows it was read from."""
    async with _record_claim(org, ns, OWED_KEY):
        with own_write_reads():  # the previous holder's row may sit on another replica
            state = await repo.all_state(org, ns)
        current = owed_in(state)
        record = change(current)
        detail: dict[str, Any] = {"at": int(time.time()), "paths": record}
        revision = (owed_revision(state) if current else sha) if record else ""
        if revision:
            detail["sha"] = revision
        await repo.rewrite_state(org, ns, OWED_KEY, str(len(record)), detail=json.dumps(detail))
    return record, state


async def enqueue_pending(
    repo: Any,
    org: str,
    ns: str,
    overflow: list[str],
    *,
    head: str,
    pending_max: int,
    pages: list[Page],
) -> tuple[int, int, int]:
    """Keep earlier entries. A full queue leaves a cursor at the first unqueued path. The
    step's lookups (`pages`) are saved beside the record's; a record with no room for all of
    them gives way to a lap for the step at `head` (`_start_lap`), which reads every path of
    theirs, and of the lookups and retries saved before, so the record keeps none."""
    async with _record_claim(org, ns, PENDING_KEY):
        existing, detail = await read_pending(repo, org, ns)
        extra = sorted(set(overflow) - set(existing))
        # Let saved lookups and a lap refill the queue before more commits do: a step's
        # paths then wait as lookups, which the drain stages in turn with the lap's pages.
        scans: list[Scan] = detail["scans"]
        room = 0 if scans or detail["rederive"] else max(0, pending_max - len(existing))
        queued, unqueued = extra[:room], set(extra[room:])
        # A path already in the drain may need a second repair at this head.
        # Change the batch id even when no path was added.
        if queued or set(overflow).intersection(existing):
            await write_pending(
                repo,
                org,
                ns,
                existing + queued,
                head=head,
                dropped_total=int(detail.get("dropped_total") or 0),
            )
        lapping = detail["rederive"] is not None
        if any(page.resume(unqueued) for page in pages):
            admitted = _admit_scans(detail, pages, unqueued)
            if admitted is None:
                # The lap first: a crash before the record's rewrite leaves both to drain.
                await _start_lap(repo, org, ns, head, detail["rederive"])
                lapping = True
            scans = [] if admitted is None else admitted
            await _write_scans(repo, org, ns, scans, detail["since"])
        return len(queued), len(existing) + len(queued), len(scans) + lapping


# ---------------------------------------------------------------------------
# re-extraction
# ---------------------------------------------------------------------------


async def reextract_paths(
    repo: Any,
    org: str,
    ns: str,
    paths: list[str],
    *,
    commit_sha: str,
    git_dir: str,
    show_file: Any,
    ingest_file: Any,
    embedding_model: str,
    stop_after: float | None = None,
    denylist: Denylist | None = None,
) -> DependentsResult:
    """ingest_file(edges_only=True) for each path at `commit_sha`. A path absent at that
    commit (deleted later in the same window) is skipped; one path's failure never stops the
    batch, and a write a round lost raises once that round's paths have run, before the next
    round starts (`RoundReads.check_landed`)."""
    out = DependentsResult()
    from server.settings import settings

    sem = asyncio.Semaphore(max(1, int(settings.code_ingest_dependents_concurrency)))
    from server.code.app.index.round_reads import RoundReads, round_size, rounds

    size = round_size()
    for batch in rounds(list(paths), size):
        if stop_after is not None and time.monotonic() >= stop_after:
            out.deferred_paths.extend(batch)
            continue
        # A batch's per-path reads (edges, declined sites, guards, the call names) from
        # one statement each, like a commit's round, and its rows one INSERT per table.
        # Dependents write no symbols, so the prefetched name table holds for the whole
        # batch.
        reads = RoundReads(repo, org, ns) if size > 0 else repo
        sources = await _batch_sources(batch, git_dir, commit_sha, show_file, out)
        if size > 0:
            await reads.prefetch(sources, denylist, edges_only=True)
        try:
            await asyncio.gather(
                *(
                    _reextract_one(
                        reads,
                        org,
                        ns,
                        path,
                        sources[path],
                        sem,
                        out,
                        commit_sha=commit_sha,
                        embedding_model=embedding_model,
                        ingest_file=ingest_file,
                        stop_after=stop_after,
                        denylist=denylist,
                    )
                    for path in batch
                    if path in sources
                )
            )
        finally:
            if size > 0:
                await reads.flush()
        if size > 0:
            # a dropped write fails the batch rather than count its paths re-derived
            reads.check_landed()
    return out


async def _batch_sources(
    batch: list[str],
    git_dir: str,
    commit_sha: str,
    show_file: Any,
    out: DependentsResult,
) -> dict[str, bytes]:
    """The batch's sources at `commit_sha`; an absent path, or one over
    `code_ingest_max_file_bytes` (which re-derives nothing), is counted skipped. Each read
    starts a git process, so at most a round's worth run at once, and one at a time when
    `code_ingest_round_files` is 0 and the whole drain is one batch."""
    from server.code.app.index.gitrepo import BlobTooLarge
    from server.code.app.index.round_reads import round_size
    from server.settings import settings

    cap = settings.code_ingest_max_file_bytes
    reading = asyncio.Semaphore(round_size() or 1)

    async def _read(path: str) -> bytes | None:
        async with reading:
            try:
                source: bytes | None = await show_file(git_dir, commit_sha, path, max_bytes=cap)
            except BlobTooLarge:
                return None
            return source

    got = await asyncio.gather(*(_read(p) for p in batch))
    sources = {}
    for path, source in zip(batch, got, strict=True):
        if source is None:
            out.skipped += 1
        else:
            sources[path] = source
    return sources


async def _reextract_one(
    repo: Any,
    org: str,
    ns: str,
    path: str,
    source: bytes,
    sem: asyncio.Semaphore,
    out: DependentsResult,
    *,
    commit_sha: str,
    embedding_model: str,
    ingest_file: Any,
    stop_after: float | None,
    denylist: Denylist | None,
) -> None:
    parsed = getattr(repo, "parsed", None)
    extra: dict[str, Any] = (
        {"parsed": parsed[path]} if isinstance(parsed, dict) and path in parsed else {}
    )
    if denylist is not None:
        extra["denylist"] = denylist
    async with sem:
        if stop_after is not None and time.monotonic() >= stop_after:
            out.deferred_paths.append(path)
            return
        try:
            stats = await ingest_file(
                repo,
                org,
                ns,
                path=path,
                source=source,
                commit_sha=commit_sha,
                embedding_model=embedding_model,
                embedder=None,
                edges_only=True,
                **extra,
            )
        except Exception as e:  # noqa: BLE001 — per path
            out.errors += 1
            out.failed_paths.append(path)
            logger.warning("dependents: %s failed: %s", path, e)
            return
        # refused tombstones and a failed extraction's retired edges move risk rows too
        out.caller_moves += getattr(stats, "caller_moves", [])
        out.call_sources += getattr(stats, "call_sources", [])
        if getattr(stats, "skipped", False):
            out.skipped += 1
            return
        if getattr(stats, "error", ""):
            out.errors += 1
            out.failed_paths.append(path)
            return
        out.reingested += 1
        out.edges_new += int(getattr(stats, "edges_new", 0))
        out.edges_tombstoned += int(getattr(stats, "edges_tombstoned", 0))
        out.misses_new += int(getattr(stats, "misses_new", 0))
        out.misses_tombstoned += int(getattr(stats, "misses_tombstoned", 0))
        out.misses_refreshed += int(getattr(stats, "misses_refreshed", 0))


# ---------------------------------------------------------------------------
# per-commit entry point
# ---------------------------------------------------------------------------


async def run_for_commit(
    repo: Any,
    org: str,
    ns: str,
    *,
    delta: CommitDelta,
    commit_sha: str,
    git_dir: str,
    show_file: Any,
    is_ancestor: Any | None,
    ingest_file: Any,
    embedding_model: str,
    dependents_enabled: bool,
    closure_enabled: bool,
    max_files: int,
    pending_max: int,
    closure_max_names: int,
    closure_max_sites: int,
    stop_after: float | None = None,
    denylist: Denylist | None = None,
) -> tuple[ClosureRepairResult | None, DependentsResult | None]:
    """Closure repair first (it retires miss rows the dependents set would otherwise
    re-extract), then the bounded dependents re-extraction. Every read is a key read: misses
    by callee_name, edges by to_symbol_id, definitions by name. `is_ancestor` is None at the
    branch head, past which no row was written."""
    modules = delta.binding_paths if dependents_enabled else []
    if (delta.empty and not modules) or not (dependents_enabled or closure_enabled):
        return None, None

    # the same per-commit cap on each side: a generated file that adds
    # thousands of names is not an occasion to read thousands of key ranges
    truncated = (
        len(delta.names_added) > closure_max_names or len(delta.names_removed) > closure_max_names
    )
    added = set(sorted(delta.names_added)[:closure_max_names])
    removed = set(sorted(delta.names_removed)[:closure_max_names])
    names = sorted(added | removed)
    misses = (
        await repo.live_call_misses_for_names(
            org,
            ns,
            names,
            limit=closure_max_sites,
        )
        if names
        else []
    )
    name_table: dict[str, list[tuple[str, str, str]]] = (
        await repo.name_candidates(org, ns, sorted(added)) if added else {}
    )

    closure: ClosureRepairResult | None = None
    resolved_keys: set[tuple[str, str, int, str]] = set()
    if closure_enabled:
        t0 = time.monotonic()
        closure = ClosureRepairResult(
            names=len(added),
            sites_read=len(misses),
            truncated=truncated,
            names_unique=sum(1 for n in added if len(name_table.get(n, [])) == 1),
        )
        resolvable, targets, left = plan_closure_repair(misses, name_table, added)
        closure.left_declined = left
        edge_rows = []
        miss_tombstones = []
        for m, t in zip(resolvable, targets, strict=True):
            # The parser needs the imported class or module to verify these calls.
            if dependents_enabled and (
                str(m["path"]).endswith(".java") or rust_calls.caller_path(str(m["path"]))
            ):
                continue
            edge_rows.append(
                build_row(
                    "code_edges",
                    org=org,
                    namespace=ns,
                    tier="treesitter",
                    edge_kind="calls",
                    to_symbol_id=t["symbol_id"],
                    from_symbol_id=str(m["from_symbol_id"]),
                    path=str(m["path"]),
                    line=int(m["line"]),
                    from_qualified_name=str(m.get("from_qualified_name") or ""),
                    to_qualified_name=t["qualified_name"],
                    confidence=REPO_WIDE_CONFIDENCE,
                    site_ranges=m.get("site_ranges", []),
                    indexed_commit=commit_sha,
                )
            )
            miss_tombstones.append(CodeRepo.tombstone_of("code_call_sites_unresolved", m))
            resolved_keys.add(
                (str(m["callee_name"]), str(m["path"]), int(m["line"]), str(m["from_symbol_id"]))
            )
        # one insert per table for the whole commit (insert volume, not row
        # count, is what a shared merge tree pays for)
        await repo.insert_rows("code_edges", edge_rows)
        await repo.insert_rows("code_call_sites_unresolved", miss_tombstones)
        closure.resolved = len(edge_rows)
        closure.ms = int((time.monotonic() - t0) * 1000)

    if not dependents_enabled:
        return closure, None

    t1 = time.monotonic()
    miss_paths = [
        str(m["path"])
        for m in misses
        if (str(m["callee_name"]), str(m["path"]), int(m["line"]), str(m["from_symbol_id"]))
        not in resolved_keys
    ]
    ambiguous_ids = sorted(
        {c[0] for n in added if len(name_table.get(n, [])) > 1 for c in name_table[n]}
    )
    with own_write_reads():
        pages = await first_pages(
            repo,
            org,
            ns,
            modules=modules,
            tomb_ids=sorted(delta.symbols_tombstoned),
            ambiguous_ids=ambiguous_ids,
            names=names,
            miss_paths=miss_paths,
            misses_full=len(misses) >= closure_max_sites,
            stop_after=stop_after,
        )

    def source(*kinds: str) -> list[str]:
        return [path for page in pages if page.scan.kind in kinds for path in page.paths]

    paths, by_source = derive_dependents(
        delta,
        miss_paths=source("misses"),
        tombstoned_edge_paths=source("retired"),
        binding_paths=source("imports", "readers"),
        ambiguous_edge_paths=source("ambiguous"),
    )
    now, overflow = split_by_cap(paths, max_files)
    # A path a newer commit wrote is re-resolved at the head by the drain: its rows are past
    # `commit_sha`, so this commit's bytes are not the ones they were built from.
    newer = (
        await newer_paths(repo, org, ns, git_dir, commit_sha, now, is_ancestor=is_ancestor)
        if is_ancestor is not None
        else set()
    )
    now = [p for p in now if p not in newer]
    overflow.extend(sorted(newer))
    deps = await reextract_paths(
        repo,
        org,
        ns,
        now,
        commit_sha=commit_sha,
        git_dir=git_dir,
        show_file=show_file,
        ingest_file=ingest_file,
        embedding_model=embedding_model,
        stop_after=stop_after,
        denylist=denylist,
    )
    deps.candidates = len(paths)
    deps.by_source = by_source
    deps.kept_newer = len(newer)
    overflow.extend(deps.retry_paths)
    if overflow or any(page.more for page in pages):
        deps.enqueued = True
        deps.queued, deps.pending_total, deps.scans = await enqueue_pending(
            repo,
            org,
            ns,
            overflow,
            head=commit_sha,
            pending_max=pending_max,
            pages=pages,
        )
    deps.ms = int((time.monotonic() - t1) * 1000)
    return closure, deps


@dataclass
class DrainResult:
    files: int = 0
    skipped: int = 0
    errors: int = 0
    remaining: int = 0
    scans: int = 0  # saved lookups and retries, and the lap if one runs (`_queued`)
    # the drain moved nothing on: it re-extracted or skipped no path and left no fewer
    # lookups than it found, as a target past the read ceiling or a failing retry does
    held: bool = False


def _lap_turn(detail: dict[str, Any]) -> bool:
    """Whether an empty path queue stages the lap's next page rather than a saved lookup's:
    the two go in turn while both remain, so a retry that keeps failing cannot hold the lap
    and the lap cannot hold a later step's lookups for the rest of its run."""
    lap: Lap | None = detail["rederive"]
    return lap is not None and not (detail["scans"] and lap.lookup_next)


async def _stage_lap(
    repo: Any, org: str, ns: str, head: str, lap: Lap
) -> tuple[list[str], dict[str, Any]]:
    """Publish the lap's next page of live paths to the path queue, then move the lap past
    it, wrap it to the first path, or clear it at its end. The page is read outside the
    claim, as `_stage_scan` reads a lookup's, and published only if the queue is still empty
    and the lap has not moved."""
    from server.settings import settings

    size = max(1, min(PAGE_PATHS, settings.code_ingest_dependents_pending_max))
    with own_write_reads():
        page = await repo.live_paths_page(org, ns, lap.after, size + 1)
    if lap.wrapped:
        page = [path for path in page if path <= lap.until]
    staged = page[:size]
    if len(page) > size:
        moved: Lap | None = replace(lap, after=staged[-1], lookup_next=True)
    elif lap.until and not lap.wrapped:
        moved = replace(lap, after="", wrapped=True, lookup_next=True)
    else:
        moved = None
    async with _record_claim(org, ns, PENDING_KEY):
        paths, detail = await read_pending(repo, org, ns)
        if paths or detail["rederive"] != lap:
            return paths, detail
        if staged:
            await write_pending(
                repo,
                org,
                ns,
                staged,
                head=head,
                dropped_total=int(detail.get("dropped_total") or 0),
            )
        await _write_lap(repo, org, ns, moved)
        return await read_pending(repo, org, ns)


async def _stage_scan(
    repo: Any, org: str, ns: str, head: str, detail: dict[str, Any]
) -> tuple[list[str], dict[str, Any]]:
    """Publish the next page to the path queue before advancing its cursor. A crash between
    writes can repeat paths, never skip them. The page of the first lookup in `detail`, the
    record the drain read with an empty queue, is read outside the claim, which cuts its
    block at 12 of its 30 seconds and each statement at 4.5, while a read split for a
    ceiling runs several statements. It is published only if the queue is still empty and
    the same lookup is still first."""
    from server.settings import settings

    scans: list[Scan] = detail["scans"]
    size = max(1, min(PAGE_PATHS, settings.code_ingest_dependents_pending_max))
    with own_write_reads():
        pages = await scans[0].read(repo, org, ns, size)
    async with _record_claim(org, ns, PENDING_KEY):
        paths, detail = await read_pending(repo, org, ns)
        if paths or detail["scans"][:1] != scans[:1]:
            return paths, detail
        scans = detail["scans"]
        if staged := [path for page in pages for path in page.paths]:
            await write_pending(
                repo,
                org,
                ns,
                staged,
                head=head,
                dropped_total=int(detail.get("dropped_total") or 0),
            )
        cursors = [cursor for page in pages if (cursor := page.resume(set()))]
        rest = _earliest([*scans[1:], *cursors])
        await _write_scans(repo, org, ns, rest, detail["since"])
        if (lap := detail["rederive"]) is not None and lap.lookup_next:
            await _write_lap(repo, org, ns, replace(lap, lookup_next=False))
        return await read_pending(repo, org, ns)


async def drain_pending(
    repo: Any,
    org: str,
    ns: str,
    *,
    head: str,
    git_dir: str,
    budget: int,
    show_file: Any,
    ingest_file: Any,
    embedding_model: str,
    load_rules: Any = None,
    stop_after: float | None = None,
) -> DrainResult:
    """Re-extract up to `budget` queued paths at `head` and write the rest back. A drain
    that starts on an empty path queue first stages the next page of a saved lookup or of
    the lap (`_lap_turn`); `drain_staged` drains again while either remains."""
    paths, detail = await read_pending(repo, org, ns)
    out = DrainResult(remaining=len(paths), scans=_queued(detail))
    before = out.scans
    if budget <= 0 or (stop_after is not None and time.monotonic() >= stop_after):
        return out
    if not paths and out.scans:
        if lap_turn := _lap_turn(detail):
            paths, detail = await _stage_lap(repo, org, ns, head, detail["rederive"])
        else:
            paths, detail = await _stage_scan(repo, org, ns, head, detail)
        out.scans = _queued(detail)
        # A lap page moves the lap on, wraps it or ends it, even with no path on it.
        out.held = not (paths or lap_turn) and out.scans >= before
    if not paths:
        return out
    denylist = await load_rules() if load_rules is not None else None
    now, rest = paths[:budget], paths[budget:]
    res = await reextract_paths(
        repo,
        org,
        ns,
        now,
        commit_sha=head,
        git_dir=git_dir,
        show_file=show_file,
        ingest_file=ingest_file,
        embedding_model=embedding_model,
        stop_after=stop_after,
        denylist=denylist,
    )
    out.files, out.skipped, out.errors = res.reingested, res.skipped, res.errors
    async with _record_claim(org, ns, PENDING_KEY):
        current, latest = await read_pending(repo, org, ns)
        out.scans = _queued(latest)
        if current != paths or latest.get("batch") != detail.get("batch"):
            out.remaining = len(current)
            return out
        rest = sorted(res.deferred_paths) + rest
        if res.failed_paths and out.scans:
            # A broken file must yield to the next lookup or lap page. Save its retry
            # first so a crash before clearing the path queue cannot lose it.
            retry = Scan("retry", tuple(sorted(res.failed_paths)))
            if retry not in latest["scans"]:
                await _write_scans(repo, org, ns, [*latest["scans"], retry], latest["since"])
                out.scans += 1
        else:
            rest.extend(sorted(res.failed_paths))
        await write_pending(
            repo,
            org,
            ns,
            rest,
            head=head,
            dropped_total=int(detail.get("dropped_total") or 0),
        )
    out.remaining = len(rest)
    out.held = not (out.files or out.skipped) and out.scans >= before
    return out


async def drain_staged(
    repo: Any,
    org: str,
    ns: str,
    *,
    head: str,
    git_dir: str,
    budget: int,
    show_file: Any,
    ingest_file: Any,
    embedding_model: str,
    load_rules: Any = None,
    stop_after: float | None = None,
    rounds: int | None = None,
) -> int:
    """`drain_pending` until `budget` paths are spent, `stop_after` passes or `rounds`
    drains ran, again only while a drain emptied the path queue and lookups or a lap remain,
    and until as many drains as those remain were held (`DrainResult.held`), so a target
    past the read ceiling or a retry that fails again is tried at most once for each lookup
    remaining, not once per path of the budget. Every path a drain tried spends the budget,
    skipped or failed too, and a drain that tried none, such as one whose page held no
    paths, spends one. Returns the paths re-extracted."""
    drained = done = held = 0
    while budget > 0 and (rounds is None or done < rounds):
        if stop_after is not None and time.monotonic() >= stop_after:
            break
        result = await drain_pending(
            repo,
            org,
            ns,
            head=head,
            git_dir=git_dir,
            budget=budget,
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model=embedding_model,
            load_rules=load_rules,
            stop_after=stop_after,
        )
        drained += result.files
        budget -= max(1, result.files + result.skipped + result.errors)
        done += 1
        held += result.held
        if result.remaining or not result.scans or held >= result.scans:
            break
    return drained
