"""Bounded reverse lookups for the dependents pass, in source-path order."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from itertools import batched
from typing import Any

from server.code.domain.extract.py_member_reads import READ_DEPENDENCY
from server.code.domain.extract.treesitter import file_symbol_id
from server.core.ch import statement_ceilings

PYTHON_EXTS = (".py", ".pyi")

# One first page across the commit. Remaining groups start on a later drain.
PAGE_PATHS = 5000
PAGE_READS = 8
TARGETS_PER_READ = 1000
_TARGET_EDGES = ("calls", "inherits", "fixture_use", "reads", READ_DEPENDENCY)
_EDGE_KINDS = {
    "retired": _TARGET_EDGES,
    "readers": _TARGET_EDGES,
    "imports": ("includes",),
    "ambiguous": ("calls",),
}


@dataclass(frozen=True)
class Scan:
    kind: str
    keys: tuple[str, ...]
    after: str = ""

    async def read(self, repo: Any, org: str, ns: str, limit: int) -> Page:
        """Look ahead one path. A full last page needs no empty follow-up read."""
        if self.kind == "retry":
            return Page(self, list(self.keys[:limit]), len(self.keys) > limit)
        # The sort key starts with the target. A path cursor alone cannot
        # bound the aggregation. A partial page must never advance the cursor.
        with statement_ceilings(
            max_execution_time=10,
            max_rows_to_read=2_000_000,
            max_bytes_to_read=256 * 1024 * 1024,
            max_memory_usage=256 * 1024 * 1024,
            max_result_bytes=16 * 1024 * 1024,
        ):
            if self.kind == "misses":
                paths = await repo.live_miss_paths_for_names(
                    org, ns, list(self.keys), after=self.after, limit=limit + 1
                )
            else:
                rows = await repo.live_edges_to_symbols(
                    org,
                    ns,
                    list(self.keys),
                    edge_kinds=list(_EDGE_KINDS[self.kind]),
                    max_confidence=0.65 if self.kind == "ambiguous" else None,
                    after=self.after,
                    limit=limit + 1,
                )
                paths = [str(row["path"]) for row in rows]
        return Page(self, paths[:limit], len(paths) > limit)


@dataclass
class Page:
    scan: Scan
    paths: list[str] = field(default_factory=list)
    more: bool = True

    def resume(self, unqueued: set[str]) -> Scan | None:
        """Only step past a path once its repair or its queue entry is durable."""
        if self.scan.kind == "retry":
            # Retried paths are staged directly, with no reverse lookup.
            rest = self.scan.keys[len(self.paths) :]
            return Scan("retry", rest) if rest else None
        after = self.scan.after
        for path in self.paths:
            if path in unqueued:
                break
            after = path
        else:
            if not self.more:
                return None
        return Scan(self.scan.kind, self.scan.keys, after)


async def first_pages(
    repo: Any,
    org: str,
    ns: str,
    *,
    modules: list[str],
    tomb_ids: list[str],
    ambiguous_ids: list[str],
    names: list[str],
    miss_paths: list[str],
    misses_full: bool,
    stop_after: float | None,
) -> list[Page]:
    """Keep the closure pass's paths if all its sites fit. Otherwise look
    up the paths still declined after the closure writes, in cursor order."""
    pages: list[Page] = []
    if names and not misses_full and len(names) <= TARGETS_PER_READ:
        pages.append(Page(Scan("misses", tuple(names)), sorted(set(miss_paths)), False))
        names = []
    files = {p: file_symbol_id(p) for p in modules}
    readers = [key for p, key in files.items() if p.endswith(PYTHON_EXTS)]
    remaining, reads = PAGE_PATHS, PAGE_READS
    for kind, targets in (
        ("retired", tomb_ids),
        ("ambiguous", ambiguous_ids),
        ("imports", list(files.values())),
        ("readers", readers),
        ("misses", names),
    ):
        for batch in batched(targets, TARGETS_PER_READ):
            scan = Scan(kind, batch)
            if (
                not reads
                or not remaining
                or (stop_after is not None and time.monotonic() >= stop_after)
            ):
                pages.append(Page(scan))
                continue
            page = await scan.read(repo, org, ns, remaining)
            pages.append(page)
            remaining -= len(page.paths)
            reads -= 1
    return pages
