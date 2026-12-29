"""A fork's pull requests under its original's name: a build before this one read a GitHub
entry's pull requests from the repository its `repo` names. The fork's own are the rows
stored since `closing.note_remote` marked its ledger."""

from collections.abc import Sequence
from typing import Any

from server.code.app.closing import REMOTE_HISTORY
from server.code.domain.index.repos import RepoConfig, configured_repos
from server.code.store.index.repo import CodeRepo


def forks_beside_original() -> list[RepoConfig]:
    """The entries whose remote names another repository than their `repo`, beside an entry
    of that `repo` with another remote repository. Decided from the entries in memory."""
    entries = configured_repos()
    return [
        c
        for c in entries
        if c.remote_repo != c.repo
        and any(
            (o.org, o.repo) == (c.org, c.repo) and o.remote_repo != c.remote_repo for o in entries
        )
    ]


async def merges(
    repo: Any, org: str, ns: str, *, prs: Sequence[int], shas: Sequence[str]
) -> list[Any]:
    """`repo.pr_merges`, for such a fork only the rows its remote's reads stored."""
    fork = any((c.org, c.namespace) == (org, ns) for c in forks_beside_original())
    own = {"mark": REMOTE_HISTORY} if fork else {}
    found: list[Any] = await repo.pr_merges(org, ns, prs=prs, shas=shas, **own)
    return found


async def findings(ch: Any) -> list[str]:
    """One line for each such fork that holds rows from before the mark. Reads only."""
    found = []
    for c in forks_beside_original():
        if n := await CodeRepo(ch).prs_before_mark(c.org, c.namespace, REMOTE_HISTORY):
            found.append(
                f"pull requests stored for {c.remote_repo} ({c.namespace}) that are most "
                f"likely {c.repo}'s: {n}; an earlier build read them by the entry's name"
            )
    return found
