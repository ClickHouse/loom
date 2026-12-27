"""A commit the walk reaches late leaves the files a newer commit already wrote.

The reconcile heal and the extractor re-chunk write files at the head while the commit
walk can be far behind it, so a walked commit's write would put its older content over
theirs. Ancestry decides, not write time: a row from the walked commit itself, an
ancestor, a commit on another line of history or no row at all is written as before.
"""

from __future__ import annotations

from typing import Any

from server.code.app.index import gitrepo
from server.core.ch import own_write_reads


async def newer_paths(
    repo: Any,
    org: str,
    ns: str,
    git_dir: str,
    sha: str,
    paths: list[str],
    checked: dict[str, bool],
) -> set[str]:
    """The paths whose live file row a descendant of `sha` wrote. `checked` holds each
    stored commit's answer for `sha` across the caller's rounds, so each commit is asked
    of the mirror once."""
    with own_write_reads():  # a heal's row written a moment ago through another replica
        stored = await repo.live_commits_for_paths(org, ns, paths)
    for commit in set(stored.values()) - checked.keys():
        # None (a commit the mirror does not hold) is not a descendant
        checked[commit] = commit != sha and await gitrepo.is_ancestor(git_dir, sha, commit) is True
    return {path for path, commit in stored.items() if checked[commit]}
