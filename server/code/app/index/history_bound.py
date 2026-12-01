"""Where a namespace's indexed head sits in the merged-PR ledger's clock.

The ledger is filled from the forge up to now, whatever commit the index is at. An
index of an older checkout (a release branch, a pinned deployment, a bisect checkout)
therefore holds changes its code does not have. Each writer of `git_head` publishes the
`history_until` state row for the head it indexed (the ingest pass, `loom code
backfill`), as does the `code_graph_stats` pass before it mines co-change rows, and the
ledger reads that rank or link by history compare `merged_at` with it
(`server.code.store.index.sql._head_bound`).

The bound is by ancestry, written as a time: the merge time of the newest ledger change
among the head's first-parent commits. A forge records a merge a second or more after
the merge commit's committer time, and tens of minutes after it under a merge queue, so
the head's committer time would leave out changes the head contains; it is used only
when the ledger names none of those commits.

A read that names a commit asks the mirror the same question directly (`contains`): the
namespace answers about a commit only when its indexed head contains it, and a commit
outside it reads as one the mirror does not hold.

A read of an unmerged pull request's head (`pull_head`) is of a change outside every
head, read against the index. The mirror keeps that ref after the merge, so a pull
request merged after the indexed head reads as one whose head the mirror lacks.
"""

from __future__ import annotations

import logging
from typing import Any

from server.code.app.index import commit_coverage, gitrepo
from server.code.store.index.sql import HISTORY_UNTIL_KEY
from server.core.ch import sequential_reads

logger = logging.getLogger("loom.code_index.history_bound")

# First-parent commits of the head searched for a change the ledger holds. A head
# further than this past the newest such change is bounded by its committer time.
CHAIN_COMMITS = 200


async def contains(git_dir: str, head: str, sha: str) -> bool:
    """Whether the indexed head `head` contains the commit `sha` (equal to it, or an
    ancestor of it on the mirror at `git_dir`): the bound for a read that names a
    commit, as `_head_bound` is for a read of the ledger. A namespace with no head
    indexes nothing and bounds nothing. A commit the mirror cannot place under the
    head (it lacks one of the two, or this host has no mirror) is not contained."""
    return not head or bool(await commit_coverage.covered(git_dir, sha, head))


async def holds(repo: Any, org: str, ns: str, git_dir: str, sha: str) -> bool:
    """`contains` against the namespace's indexed head, read now."""
    return await contains(git_dir, await repo.get_state(org, ns, "git_head"), sha)


async def pull_head(repo: Any, org: str, ns: str, git_dir: str, branch: str, pr_number: int) -> str:
    """The mirror's `refs/pull/N/head` for a read of an unmerged change; '' when the
    mirror lacks it, and for a pull request merged after the indexed head: one whose
    head is on the namespace's branch outside the indexed head, or one the ledger or
    the items sync records as merged after it (a squash or a rebase leaves the head
    off the branch). A head the indexed head contains is of a change merged inside
    it and is returned. A head the mirror cannot place against the branch is not
    returned, and a state or record read that fails raises."""
    head = await gitrepo.pull_head_sha(git_dir, pr_number)
    if not head or await holds(repo, org, ns, git_dir, head):
        return head
    if await gitrepo.is_ancestor(git_dir, head, f"refs/heads/{branch}") is not False:
        return ""  # on the branch after the indexed head, or git gave no answer
    return "" if await repo.merged_past_head(org, ns, pr_number) else head


async def resolve(cfg: Any, repo: Any, head: str) -> int:
    """The bound for `head`, unix seconds: the merge time of the newest ledger change
    among its first `CHAIN_COMMITS` first-parent commits, else its committer time."""
    chain = await gitrepo.first_parent_times(cfg.git_dir, head, CHAIN_COMMITS)
    landed = await repo.newest_merge_among(cfg.org, cfg.namespace, [sha for sha, _ in chain])
    return int(landed or chain[0][1])


async def publish(cfg: Any, repo: Any) -> None:
    """Write the `history_until` row for the namespace's indexed head: value = the
    bound, detail = the head. Every call resolves it again, since the ledger can gain
    the head's own change after the index reached it; the row is written only when it
    changes. The state is read with sequential consistency: the caller may have written
    `git_head` a moment ago, on another replica. Soft: a failure leaves the row of an
    earlier head, which the reads ignore, so history is unbounded until a later call
    publishes."""
    org, ns = cfg.org, cfg.namespace
    try:
        with sequential_reads():
            state = await repo.all_state(org, ns)
        head = str((state.get("git_head") or {}).get("value") or "")
        if not head:
            return
        until = str(await resolve(cfg, repo, head))
        row = state.get(HISTORY_UNTIL_KEY) or {}
        if (row.get("value"), row.get("detail")) != (until, head):
            await repo.set_state(org, ns, HISTORY_UNTIL_KEY, until, detail=head)
    except Exception as e:  # noqa: BLE001 — never fail a pass or a backfill over an advisory row
        logger.warning("history bound not published for %s: %s", ns, e)
