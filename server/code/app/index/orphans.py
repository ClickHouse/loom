"""The rows a build that does not retire them left live: the facet, contract and registration
rows of paths with no live file row, and the chunks and symbols a file past
`code_ingest_max_file_bytes` kept behind its error row.

Every read runs at sequential consistency, so a row another replica wrote a moment ago is
seen, and as a decision statement: the answer decides what is retired. A read leaves a path
whose newest row is younger than twice the ingest pass's deadline. Every writer that indexes
from git holds the refresh lease the caller runs under, so that age is only a margin, for a
write that a pass sent before its lease lapsed: an ingest writes these rows before the file
row. The embed writers hold none, but they only rewrite a chunk row they read live: a chunk
rewritten after its retirement stays live until a later scan retires it."""

from __future__ import annotations

from typing import Any

from server.code.app.index.ingest_stats import SKIPPED
from server.code.store.index.files import OrphanTable
from server.core.ch import decision_reads, sequential_reads
from server.settings import settings

_BATCH = 100  # not a setting: the paths one read of live rows names
# The tables the retirement scan and `loom code backfill --contract-facets` sweep
FACET_TABLES: tuple[OrphanTable, ...] = ("code_test_facets", "code_contract_facets")
# The repository's read of a batch of paths' live rows in each table
_LIVE_ROWS: dict[OrphanTable, str] = {
    "code_test_facets": "live_facets_for_paths",
    "code_contract_facets": "live_contracts_for_paths",
    "code_registrations": "live_registrations_for_paths",
}


def _grace_s() -> int:
    """How old, in seconds, a path's newest row must be before a read names it: twice the
    ingest pass's deadline."""
    return 2 * settings.code_ingest_max_pass_seconds


async def retire_orphan_rows(
    repo: Any, org: str, ns: str, tables: tuple[OrphanTable, ...], *, limit: int
) -> tuple[int, bool]:
    """Tombstone the live rows, in each of `tables`, of at most `limit` paths with no live
    file row whose newest row there is older than twice the ingest pass's deadline
    (`_grace_s`). Answers the number of paths whose rows it tombstoned, and whether every
    read came back short of `limit`. A failed read or insert raises."""
    retired: set[str] = set()
    done = True
    grace_s = _grace_s()
    with sequential_reads(), decision_reads():
        for table in tables:
            paths = await repo.orphan_paths(org, ns, table, grace_s, limit)
            done = done and len(paths) < limit
            for start in range(0, len(paths), _BATCH):
                batch = paths[start : start + _BATCH]
                live = await getattr(repo, _LIVE_ROWS[table])(org, ns, batch)
                rows = [repo.tombstone_of(table, r) for held in live.values() for r in held]
                if rows:
                    await repo.insert_rows(table, rows)
                retired.update(path for path, held in live.items() if held)
    return len(retired), done


async def oversize_leftovers(repo: Any, org: str, ns: str, *, model: str, limit: int) -> list[str]:
    """At most `limit` paths whose file row records the size cap and that still hold a live
    chunk of `model` or a live treesitter symbol, the newest older than twice the ingest
    pass's deadline (`_grace_s`)."""
    with sequential_reads(), decision_reads():
        found: list[str] = await repo.oversize_leftover_paths(
            org, ns, model, f"{SKIPPED}: ", _grace_s(), limit
        )
    return found
