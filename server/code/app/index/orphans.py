"""The rows a build that does not retire them left live, which the retirement scan retires
(`ingest_pass._retire_refused`) and `loom code backfill --contract-facets` sweeps: the test
facets and contract facts of paths with no live file row, left by a file deleted or renamed
while such a build served, and the chunks and symbols of a file whose file row records it
past `code_ingest_max_file_bytes`, kept from the content it had before.

Every read runs at sequential consistency, so a row another replica wrote a moment ago is
seen, and as a decision statement: the answer decides what is retired."""

from __future__ import annotations

from typing import Any

from server.code.app.index.ingest_stats import SKIPPED
from server.core.ch import decision_reads, sequential_reads

_BATCH = 100  # not a setting: the paths one read of live rows names
_FACET_TABLES = ("code_test_facets", "code_contract_facets")


async def retire_orphan_facets(
    repo: Any, org: str, ns: str, *, grace_s: int, limit: int
) -> tuple[int, bool]:
    """Tombstone the live rows of at most `limit` orphan paths in each facet table (paths
    with no live file row whose newest row is older than `grace_s` seconds), one insert a
    batch. Answers the number of paths whose rows it tombstoned, and whether both reads
    came back short of `limit`, so no orphan path is left. A failed read or insert
    raises."""
    retired: set[str] = set()
    done = True
    with sequential_reads(), decision_reads():
        for table in _FACET_TABLES:
            paths = await repo.orphan_facet_paths(org, ns, table, grace_s, limit)
            done = done and len(paths) < limit
            for start in range(0, len(paths), _BATCH):
                batch = paths[start : start + _BATCH]
                if table == "code_test_facets":
                    live = await repo.live_facets_for_paths(org, ns, batch)
                else:
                    live = await repo.live_contracts_for_paths(org, ns, batch)
                rows = [repo.tombstone_of(table, r) for held in live.values() for r in held]
                if rows:
                    await repo.insert_rows(table, rows)
                retired.update(path for path, held in live.items() if held)
    return len(retired), done


async def oversize_leftovers(
    repo: Any, org: str, ns: str, *, model: str, grace_s: int, limit: int
) -> list[str]:
    """At most `limit` paths whose file row records the size cap (older than `grace_s`
    seconds) and that still hold a live chunk of `model` or a live treesitter symbol. The
    error rows stay live, so it pages through all of them until it has `limit` such paths:
    a read of the first `limit` error rows alone would come back full on every scan of a
    namespace with that many files past the cap."""
    found: list[str] = []
    after = ""
    with sequential_reads(), decision_reads():
        while len(found) < limit:
            page = await repo.oversize_error_files(org, ns, f"{SKIPPED}: ", after, grace_s, limit)
            if page:
                held = await repo.paths_with_live_rows(org, ns, model, page)
                found += [path for path in page if path in held]
            if len(page) < limit:
                break
            after = page[-1]
    return found[:limit]
