"""Pull requests an earlier release read by an entry's name: it read a GitHub entry's pull
requests and items from the repository its `repo` names. The
remote's own are the rows stored since `closing.note_remote` marked the entry's ledger."""

from typing import Any

from server.code.app.closing import REMOTE_HISTORY
from server.code.domain.index.repos import RepoConfig, configured_repos
from server.code.store.index.repo import CodeRepo


def _remote_named() -> list[RepoConfig]:
    """The entries whose remote names another repository than their `repo`."""
    return [c for c in configured_repos() if c.remote_repo != c.repo]


def own_rows(org: str, ns: str) -> dict[str, str]:
    """What such an entry's reads pass to leave out the rows stored before the mark."""
    named = any((c.org, c.namespace) == (org, ns) for c in _remote_named())
    return {"mark": REMOTE_HISTORY} if named else {}


async def findings(ch: Any) -> list[str]:
    """One line for each such entry that holds rows from before the mark. Reads only."""
    found = []
    for c in _remote_named():
        if n := await CodeRepo(ch).prs_before_mark(c.org, c.namespace, REMOTE_HISTORY):
            found.append(
                f"{n} pull requests stored for {c.remote_repo} ({c.namespace}) were read from "
                f"{c.repo}, the entry's name, by an earlier build, or from an earlier remote; "
                "they may be another repository's"
            )
    return found
