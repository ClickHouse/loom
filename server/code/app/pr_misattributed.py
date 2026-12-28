"""Forks' stored pull requests that are most likely their original's: a build before this
one read a GitHub entry's pull requests from the repository its `repo` names."""

from typing import Any

from server.code.domain.index.repos import configured_repos
from server.code.store.index.repo import CodeRepo


async def findings(ch: Any) -> list[str]:
    """One line for each entry whose remote names another repository than its `repo`, with
    rows matching those of an entry of that `repo` with another remote. Reads only."""
    entries, found = configured_repos(), []
    for c in (c for c in entries if c.remote_repo != c.repo):
        named = (o for o in entries if (o.org, o.repo) == (c.org, c.repo))
        others = sorted({o.namespace for o in named if o.remote_repo != c.remote_repo})
        if others and (n := await CodeRepo(ch).prs_shared_with(c.org, c.namespace, others)):
            found.append(
                f"pull requests stored for {c.remote_repo} ({c.namespace}) that are most "
                f"likely {c.repo}'s: {n}; an earlier build read them by the entry's name"
            )
    return found
