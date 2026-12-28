"""A commit the walk reaches late keeps the files a newer commit already wrote.

The reconcile heal, the extractor re-chunk and the backfill write files at the head while
the commit walk can be far behind it, so a walked commit's write would put its older content
over theirs. Ancestry decides, not write time: a file whose live row a descendant of the
walked commit wrote is kept as it is; one at that commit itself, an ancestor, a commit on
another line of history or one the mirror does not hold, or with no live row, is written.
"""

from __future__ import annotations

import asyncio
import itertools
from typing import Any

from server.core.ch import own_write_reads

# not a setting: a bound on one call's git processes, as the brief's git reads have
_GIT_AT_ONCE = 8


async def newer_paths(
    repo: Any,
    org: str,
    ns: str,
    git_dir: str,
    sha: str,
    paths: list[str],
    *,
    is_ancestor: Any,
    descends: dict[str, bool] | None = None,
) -> set[str]:
    """The paths whose live file row a descendant of `sha` wrote, by `is_ancestor`
    (`gitrepo.is_ancestor`). A caller of several rounds passes one `descends` to all of
    them, so the mirror is asked about each stored commit once."""
    descends = {} if descends is None else descends
    with own_write_reads():  # a heal's row written a moment ago through another replica
        rows = await repo.file_rows_for_paths(org, ns, paths)
    stored = {path: row["indexed_commit"] for path, row in rows.items()}
    descends.setdefault(sha, False)  # a row at the walked commit itself
    asked = sorted(set(stored.values()) - descends.keys())
    for batch in itertools.batched(asked, _GIT_AT_ONCE):
        answers = await asyncio.gather(*(is_ancestor(git_dir, sha, c) for c in batch))
        # None is a commit the mirror does not hold: no descendant
        descends.update((c, answer is True) for c, answer in zip(batch, answers, strict=True))
    return {path for path, commit in stored.items() if descends[commit]}
