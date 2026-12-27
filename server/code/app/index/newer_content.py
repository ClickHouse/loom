"""A commit the walk reaches late leaves the files a newer commit already wrote.

The reconcile heal and the extractor re-chunk write files at the head while the commit
walk can be far behind it, so a walked commit's write would put its older content over
theirs. Ancestry decides, not write time: a file whose live row a descendant of the
walked commit wrote is left; one at that commit itself, an ancestor, a commit on another
line of history, or with no live row, is written.
"""

from __future__ import annotations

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
    descends: dict[str, bool],
    gitrepo: Any,
) -> set[str]:
    """The paths whose live file row a descendant of `sha` wrote. `descends` keeps each
    stored commit's answer across the caller's rounds, so the mirror is asked about each
    commit once."""
    with own_write_reads():  # a heal's row written a moment ago through another replica
        rows = await repo.file_rows_for_paths(org, ns, paths)
    stored = {path: row["indexed_commit"] for path, row in rows.items()}
    for commit in set(stored.values()) - descends.keys():
        # `is_ancestor` answers None for a commit the mirror does not hold: no descendant
        descends[commit] = commit != sha and await gitrepo.is_ancestor(git_dir, sha, commit) is True
    return {path for path, commit in stored.items() if descends[commit]}
