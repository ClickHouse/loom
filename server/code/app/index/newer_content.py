"""A commit the walk reaches late leaves the files a newer commit already wrote.

The reconcile heal and the extractor re-chunk write files at the head while the commit walk
can be far behind it, so a walked commit's write would put its older content over theirs.
Ancestry decides, not write time: a file whose live row a descendant of the walked commit
wrote is left; one at that commit itself, an ancestor, a commit on another line of history,
or with no live row, is written. A read of the rows at a commit asks the same question: the
review brief counts such a file as drifted (`review_brief_build`).
"""

from __future__ import annotations

import asyncio
from typing import Any

from server.core.ch import own_write_reads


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
    missing: bool = False,
) -> set[str]:
    """The paths whose live file row a descendant of `sha` wrote, by `is_ancestor`
    (`gitrepo.is_ancestor`). A caller of several rounds passes one `descends` to all of
    them, so the mirror is asked about each stored commit once. A stored commit the mirror
    does not hold (`is_ancestor` answers None) counts as a descendant only with `missing`,
    which a reader passes: its mirror may not yet hold a commit another host's ingest wrote
    rows at. The walk writes over such a row."""
    descends = {} if descends is None else descends
    with own_write_reads():  # a heal's row written a moment ago through another replica
        rows = await repo.file_rows_for_paths(org, ns, paths)
    # a row that names no commit dates nothing
    stored = {path: c for path, row in rows.items() if (c := row["indexed_commit"])}
    descends.setdefault(sha, False)  # a row at the walked commit itself
    asked = sorted(set(stored.values()) - descends.keys())
    for start in range(0, len(asked), 8):  # eight git processes at a time
        batch = asked[start : start + 8]
        answers = await asyncio.gather(*(is_ancestor(git_dir, sha, c) for c in batch))
        descends.update(
            (c, missing if answer is None else answer)
            for c, answer in zip(batch, answers, strict=True)
        )
    return {path for path, commit in stored.items() if descends[commit]}
