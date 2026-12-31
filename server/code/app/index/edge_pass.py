"""The edges-only second pass over a commit whose every file is indexed.

A file resolves its edges against the name table as it stands, so a call to a file
indexed later binds nothing. Both builders of a first index therefore resolve every file
again once the table is complete: `loom code backfill` in one run
(`server/cli/code_backfill.py`), the ingest worker a slice per pass (`edges_slice`). Both
record the pass as owed under one state key, so either finishes what the other left.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from server.core.ch import sequential_reads
from server.settings import settings

logger = logging.getLogger("loom.code_index.edge_pass")

# Why the pass is owed, '' once it is done. The worker appends its position to the reason
# (`_Position`).
EDGES_OWED_KEY = "backfill_edges_owed:index"
FIRST_INDEX = "first-index"

# not a setting: rounds of the second resolution; a file the pass failed can write its
# bases in one, whose subclasses the next takes, and another writer can add more
REBIND_ROUNDS = 3


def edge_source(
    git_dir: str, head: str, sem: asyncio.Semaphore, *, failed: list[str], label: str
) -> Callable[[str], Awaitable[tuple[str, bytes | None]]]:
    """The edges-only pass's reader: a file over `code_ingest_max_file_bytes` reads as
    absent, its row left as the index phase (this run's or an earlier one's) wrote it. A
    read that timed out also reads as absent, and its path joins `failed`, which the pass
    tries once more; `label` names the entry in its warning."""
    from server.code.app.index import gitrepo
    from server.code.app.index.gitrepo import BlobTooLarge, GitTimedOut

    async def _source(path: str) -> tuple[str, bytes | None]:
        cap = int(settings.code_ingest_max_file_bytes)
        async with sem:
            try:
                return path, await gitrepo.show_file(git_dir, head, path, max_bytes=cap)
            except BlobTooLarge:
                return path, None
            except GitTimedOut as e:
                logger.warning("edge pass: %s %s: %s", label, path, e)
                failed.append(path)
                return path, None

    return _source


async def below_rewritten_classes(
    repo: Any, org: str, ns: str, python: set[str], since: int
) -> list[str]:
    """The `python` files holding a class up to `PY_BASES_DEPTH` levels below a class of
    a `python` file whose `inherits` rows were written from `since` on: the levels a
    file's hierarchy read climbs; the walk passes through classes of other files. A row
    to a base declared in the subclass's own file does not add that file: the file takes
    that base's bases from its parse, not from the base's rows. The walk still passes
    through the subclass. Read sequentially, right after other connections' inserts: a
    replica that lags them would miss a class."""
    from server.code.app.index.ingest_edges import PY_BASES_DEPTH
    from server.code.store.index.edges import EDGE_READ_IDS_MAX as cap
    from server.code.store.index.edges import INHERITS_WRITTEN_PAGE

    paths: set[str] = set()
    with sequential_reads():
        after = ""
        file_of: dict[str, str] = {}  # each walked class's declaring file
        while page := await repo.inherits_written_since(org, ns, since, after=after):
            file_of |= {cls: path for cls, path in page if path in python}
            if len(page) < INHERITS_WRITTEN_PAGE:
                break
            after = page[-1][0]
        ids = list(file_of)
        for _ in range(PY_BASES_DEPTH):
            below = []
            for i in range(0, len(ids), cap):
                rows = await repo.edges_for_symbols(
                    org,
                    ns,
                    ids[i : i + cap],
                    direction="callers",
                    edge_kinds=["inherits"],
                    limit=100_000,
                )
                for r in rows:
                    frm, path = str(r["from_symbol_id"]), str(r["path"])
                    if file_of[str(r["to_symbol_id"])] != path:
                        paths.add(path)
                    if frm not in file_of:
                        file_of[frm] = path
                        below.append(frm)
            ids = below
    return sorted(paths & python)


def owed_reason(owed: str) -> str:
    """Why a recorded pass is owed, without the worker's position in it."""
    return owed.partition(":")[0]


@dataclass(frozen=True)
class _Position:
    """Where the worker's pass stands. `since` is the version from which the pass wrote
    `inherits` rows, 0 before its first file; the slices may run on workers whose clocks
    differ, so each writes above it and above every stored row (`versions_after`). Once every
    file is resolved, the files below the classes those rows belong to are resolved again in
    rounds: `stamp` is the version the current round began at, 0 before it begins, and
    `after` the last path it did."""

    reason: str
    done: int = 0
    since: int = 0
    round: int = 0
    stamp: int = 0
    after: str = ""

    def __str__(self) -> str:
        return ":".join(
            str(v) for v in (self.reason, self.done, self.since, self.round, self.stamp, self.after)
        )


def _position(owed: str) -> _Position:
    """The recorded position; the start for a pass that has none, whoever recorded it."""
    reason, *rest = owed.split(":", 5)
    if len(rest) == 5 and all(n.isdigit() for n in rest[:4]):
        done, since, round_, stamp = map(int, rest[:4])
        return _Position(reason, done, since, round_, stamp, after=rest[4])
    return _Position(reason or FIRST_INDEX)


async def owe_edge_pass(repo: Any, org: str, ns: str) -> None:
    """Before files are indexed: record the pass, from its start, unless it is recorded
    so. The files can define what an already resolved one uses."""
    with sequential_reads():
        owed = await repo.get_state(org, ns, EDGES_OWED_KEY)
    if not owed or ":" in owed:
        await repo.set_state(org, ns, EDGES_OWED_KEY, owed_reason(owed) or FIRST_INDEX)


async def restart_edge_pass(repo: Any, org: str, ns: str) -> None:
    """Before a `loom code backfill` run indexes files: a pass the worker left part done
    starts over, as those files can define what an already resolved one uses."""
    with sequential_reads():
        owed = await repo.get_state(org, ns, EDGES_OWED_KEY)
    if ":" in owed:
        await repo.set_state(org, ns, EDGES_OWED_KEY, owed_reason(owed))


@dataclass(frozen=True)
class EdgeSlice:
    """What one slice did: `done` of the paths resolved so far, `resolved` files by this
    slice, `errors` of them left as the index phase wrote them: failed twice, or failed
    once with no budget left to try again."""

    done: int
    resolved: int = 0
    errors: int = 0
    finished: bool = False
    partial: bool = False  # cut by the budget


class _Resolver:
    """Edges-only resolution of paths at `head`, a file that fails tried once more."""

    def __init__(
        self,
        cfg: Any,
        repo: Any,
        head: str,
        *,
        embedding_model: str,
        denylist: Any,
        stop_after: float | None,
    ) -> None:
        self.cfg, self.repo, self.head = cfg, repo, head
        self.embedding_model, self.denylist, self.stop_after = embedding_model, denylist, stop_after
        self.sem = asyncio.Semaphore(4)
        self.failed: list[str] = []
        self.resolved = self.errors = 0

    def expired(self) -> bool:
        return self.stop_after is not None and time.monotonic() >= self.stop_after

    async def run(self, paths: list[str], *, budget: bool = True) -> int:
        """How many of `paths`, in order, were taken on before the budget (none with
        `budget` off). The files that failed, a source read among them, are tried once more
        whatever the budget, as `loom code backfill` does: the pass moves past them for
        good. Every read is sequential: the name table's last rows came from other
        connections, this slice's index phase among them, and a replica that has yet to
        receive them binds nothing."""
        with sequential_reads():
            attempted = await self._rounds(paths, budget)
            if again := self.failed:
                self.failed = []
                await self._rounds(again, False)
                self.errors += len(self.failed)
                self.failed = []
        self.resolved += attempted
        return attempted

    async def _rounds(self, paths: list[str], budget: bool) -> int:
        from server.code.app.index.bootstrap import _slice_rounds

        attempted, _ = await _slice_rounds(
            self.repo,
            self.cfg.org,
            self.cfg.namespace,
            paths,
            source=edge_source(
                self.cfg.git_dir, self.head, self.sem, failed=self.failed, label=self.cfg.label
            ),
            one=self._one,
            denylist=self.denylist,
            stop_after=self.stop_after if budget else None,
            edges_only=True,
        )
        return attempted

    async def _one(self, reads: Any, path: str, source: bytes) -> None:
        from server.code.app.index.ingest import ingest_file

        async with self.sem:
            try:
                stats = await ingest_file(
                    reads,
                    self.cfg.org,
                    self.cfg.namespace,
                    path=path,
                    source=source,
                    commit_sha=self.head,
                    embedding_model=self.embedding_model,
                    edges_only=True,
                    denylist=self.denylist,
                    parsed=reads.parsed.get(path),
                )
            except Exception as e:  # noqa: BLE001 — per-file, keep going
                self.failed.append(path)
                logger.warning("edge pass: %s %s: %s", self.cfg.label, path, e)
                return
        # An extraction that failed is returned, not raised. A parse that ran and
        # failed, including one that ran past its limit, is skipped: the index phase kept
        # the file, and its live edges stay. Only a parse that could not run is counted.
        if stats.error and not stats.skipped:
            self.failed.append(path)
            logger.warning("edge pass: %s %s: %s", self.cfg.label, path, stats.error)


async def edges_slice(
    cfg: Any,
    repo: Any,
    head: str,
    paths: list[str],
    *,
    limit: int,
    embedding_model: str,
    denylist: Any,
    stop_after: float | None,
) -> EdgeSlice:
    """Resolve the edges of up to `limit` files against the finished name table: the next
    of `paths`, all indexed at `head`, then those below the classes whose bases the pass
    wrote (`_rebind_slice`). The caller clears the record once the slice is `finished`."""
    from server.code.app.index.ingest_resolve import forget_index_reads
    from server.code.store.index import version_now, versions_after

    org, ns = cfg.org, cfg.namespace
    with sequential_reads():
        at = _position(await repo.get_state(org, ns, EDGES_OWED_KEY))
    # Another process may have built the rows this one cached, the rebinding's too.
    forget_index_reads()
    files = _Resolver(
        cfg,
        repo,
        head,
        embedding_model=embedding_model,
        denylist=denylist,
        stop_after=stop_after,
    )
    if limit <= 0 or files.expired():
        return EdgeSlice(at.done, partial=files.expired())
    # Another worker, its clock ahead of this one's, may have written the rows this slice
    # replaces, and the versions the position records.
    with sequential_reads():
        newest = await repo.newest_edge_version(org, ns)
    with versions_after(max(newest, at.since, at.stamp)):
        if at.done < len(paths):
            if not at.since:
                # Before the first write: a slice that dies halfway leaves rows its rerun
                # keeps as they are, and their subclasses are found from this version.
                at = replace(at, since=version_now())
                await repo.set_state(org, ns, EDGES_OWED_KEY, str(at))
            at = replace(at, done=at.done + await files.run(paths[at.done : at.done + limit]))
            await repo.set_state(org, ns, EDGES_OWED_KEY, str(at))
        finished = at.done >= len(paths) and await _rebind_slice(files, at, paths, limit)
    return EdgeSlice(
        at.done,
        files.resolved,
        files.errors,
        finished=finished,
        partial=not finished and files.resolved < limit and files.expired(),
    )


async def _rebind_slice(files: _Resolver, at: _Position, paths: list[str], limit: int) -> bool:
    """Resolve again the Python files below a class whose `inherits` rows the pass wrote,
    as the backfill does (`_rebind_subclasses`), within what the slice has left of `limit`
    and of its budget; True once no round is left. The walk that finds them reads from
    its first page in every slice, so none starts past the budget, and one that used the
    budget up still takes a round of files: every slice that starts a walk gets further
    than the last."""
    from server.code.app.index.round_reads import round_size
    from server.code.store.index import version_now

    if at.round >= REBIND_ROUNDS:
        return True
    if files.expired():  # the first step used the budget up
        return False
    repo, org, ns = files.repo, files.cfg.org, files.cfg.namespace
    with sequential_reads():  # a lagging replica's empty list would end the pass here
        python = set(paths) & set(await repo.live_paths_for_lang(org, ns, "python"))
    while python:
        stamp = at.stamp or version_now()
        found = await below_rewritten_classes(repo, org, ns, python, at.since)
        below = [p for p in found if p > at.after]
        if not below and not at.stamp:
            break
        left = limit - files.resolved
        if below and left <= 0:
            return False
        past = files.expired()
        take = below[: min(left, round_size() or 1) if past else left]
        took = await files.run(take, budget=not past)
        if took < len(below):
            # cut by the budget or the limit: the next slice walks again
            at = replace(at, stamp=stamp, after=below[took - 1] if took else at.after)
            await repo.set_state(org, ns, EDGES_OWED_KEY, str(at))
            return False
        # A row written behind `after` while the round ran is newer than its stamp.
        at = replace(at, since=stamp, round=at.round + 1, stamp=0, after="")
        await repo.set_state(org, ns, EDGES_OWED_KEY, str(at))
        if at.round >= REBIND_ROUNDS:
            break
        if files.expired():
            return False
    return True
