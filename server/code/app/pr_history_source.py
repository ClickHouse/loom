"""The one-time step of a GitHub entry whose stored PR history is another repository's.

A build before `PR_HISTORY_SOURCE_MIGRATION` read an entry's PRs, issues and review comments
from the repository the entry is named after; this one reads the one its remote names. An
entry fetched from `fork/app` and named `org/app` therefore holds `org/app`'s rows, and
cursors `org/app`'s reads moved. No row names its repository, so the two histories could not
be told apart once mixed: before such an entry's first read, `settle` deletes what it holds
and records the repository read from now on, and the reads start at the window's start.

A decision read back from a PR of the other repository stays. The deleted row was what tied
it to the PR's author, so the step first writes the author on the decision's lineage edge,
where a person erasure finds it (`speaker_decisions.read_back`).

A decision this build mines for such an entry names the PR's author on its edge as it is
written (`may_be_replaced`): the step runs again after a rollback, and collects no PR merged
before the window.

Until the step has run, this build mines no decision for the entry (`settled`): the rows
queued are the other repository's PRs, and a PR read from the remote would share its number
with one of them. So every decision the step finds cites the repository its row was read from.

It is for installations that ran such a build. Once none is left, this module and its calls
can go, and a citation names `display_repo` alone.
"""

from __future__ import annotations

import logging
from typing import Any, Final

from server.auth import machines
from server.code.app.index.entry_lock import EntryLockHeld, pass_lease
from server.code.domain.index.repos import repo_for_namespace
from server.core import governance_journal
from server.core.ch import decision_reads, get_client, own_write_reads
from server.workers import pass_context

logger = logging.getLogger("loom.workers.code_pr_history")

# The first build that reads by the remote. An older one would read by the name again, so
# nothing is deleted or read while one is live.
PR_HISTORY_SOURCE_MIGRATION: Final = 412
# The `code_index_state` key that names the repository an entry's history was read from,
# written only by the step: an entry without it was read from the repository of its name.
STATE_KEY: Final = "pr_history_source"
_CURSORS: Final = ("pr_cursor", "gh_items_cursor", "pr_backfill_date")


async def settle(cfg: Any, repo: Any) -> str:
    """'' once the entry's stored PR history is its remote's, so it may be read; else why it
    may not be read yet. An entry that is not read from GitHub was always read from its
    remote or its mirror. The record is written last: a step cut short is done again."""
    if await settled(cfg, repo):
        return ""
    if not await machines.fleet_at(get_client(), PR_HISTORY_SOURCE_MIGRATION):
        return (
            f"{cfg.label}: PR history not read: it is collected again from {cfg.remote_repo} "
            "once every live Loom server runs this version"
        )
    org, ns = cfg.org, cfg.namespace
    try:
        async with pass_lease("code_pr_history_source", org, ns):
            # A replica that lags would show neither another process's record nor every row,
            # and the rows counted decide what is deleted.
            with (
                own_write_reads(),
                decision_reads(),
                governance_journal.not_journalled("code.pr_history_source"),
            ):
                if await _is_the_remotes(cfg, repo):
                    return ""
                if not await _authors_kept(cfg, repo):
                    return f"{cfg.label}: PR history not read: its decisions are being rewritten"
                deleted = await repo.delete_pr_history(org, ns)
                await repo.delete_state_keys(org, ns, list(_CURSORS))
            pass_context.check_stop()
            await repo.set_state(org, ns, STATE_KEY, cfg.remote_repo)
    except EntryLockHeld:
        return f"{cfg.label}: PR history not read: another process prepares it"
    logger.info(
        "code_pr_history: %s is read from %s from now on; %d rows read from another "
        "repository deleted",
        cfg.label,
        cfg.remote_repo,
        deleted,
    )
    return ""


async def settled(cfg: Any, repo: Any) -> bool:
    """Whether the entry's stored PR history is its remote's, so a decision may be mined from
    it, or from a PR read from the remote, and cite the remote's repository."""
    return cfg.pr_source != "github" or await _is_the_remotes(cfg, repo)


def may_be_replaced(cfg: Any) -> bool:
    """Whether the step may delete rows read from the entry's own remote: after a rollback,
    for an entry named apart from its GitHub remote. A decision mined for one keeps its
    PR's author on its edge from the start."""
    return bool(cfg.pr_source == "github" and cfg.repo.lower() != cfg.remote_repo.lower())


async def cited_repository(cfg: Any, repo: Any) -> str:
    """The repository a decision read back from the entry's stored history cites
    (`display_repo`), lower-cased: the one the history was read from."""
    return f"github.com/{await source(cfg, repo)}".lower()


async def _authors_kept(cfg: Any, repo: Any) -> bool:
    """Write the author of each PR a stored decision was read back from on the decision's
    edge; False when another writer moved an edge meanwhile, so the step is done again."""
    from server.memory.app import speaker_decisions  # memory/app imports code/app

    async def authors(numbers: list[int]) -> dict[speaker_decisions.Change, str]:
        found: dict[speaker_decisions.Change, str] = await repo.pr_authors(
            cfg.org, cfg.namespace, numbers
        )
        return found

    # The remote's too: after a rollback the rows are of both.
    cited = {await cited_repository(cfg, repo), f"github.com/{cfg.remote_repo}".lower()}
    return await speaker_decisions.name_authors(cfg.org, cfg.namespace, cited, authors)


async def source(cfg: Any, repo: Any) -> str:
    """The repository the stored history was read from."""
    return str(await repo.get_state(cfg.org, cfg.namespace, STATE_KEY) or cfg.repo)


async def steady_source(repo: Any, org: str, ns: str) -> str | None:
    """The repository the namespace's history is read from, for a writer that stores what it
    makes of it (a brief, a backport verdict); None while the step has yet to delete it.
    Such a writer asks before its first read of the history, and stores nothing without an
    answer: the step runs from an unsettled entry alone, so what is made from a settled one
    outlives it. An operator who moves the remote meanwhile unsettles the entry again, so
    the writer asks once more as it stores (`unmoved`)."""
    cfg = repo_for_namespace(org, ns)
    if cfg is None or cfg.pr_source != "github":
        return ""
    read_from = (await source(cfg, repo)).lower()
    return read_from if read_from == cfg.remote_repo.lower() else None


async def unmoved(repo: Any, org: str, ns: str, read_from: str | None) -> bool:
    """Whether what was made of the history of `read_from` (`steady_source`) may be stored."""
    return read_from is not None and await steady_source(repo, org, ns) == read_from


async def ledger_remote(cfg: Any, repo: Any) -> str:
    """The remote a link to a change of the stored history is built from (`pr_web_url`):
    the entry's own, or until the step has run the one of the repository the history was
    read from, whose numbers it holds."""
    if cfg.pr_source != "github":
        return str(cfg.git_remote)
    read_from = await source(cfg, repo)
    if read_from.lower() == cfg.remote_repo.lower():
        return str(cfg.git_remote)
    return f"https://github.com/{read_from}.git"


async def _is_the_remotes(cfg: Any, repo: Any) -> bool:
    """Whether the stored history was read from the repository the remote names, compared as
    GitHub compares names, without case."""
    return bool((await source(cfg, repo)).lower() == cfg.remote_repo.lower())
