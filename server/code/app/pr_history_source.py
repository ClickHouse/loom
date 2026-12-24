"""The one-time step of a GitHub entry whose stored PR history is another repository's.

A build before `PR_HISTORY_SOURCE_MIGRATION` read an entry's PRs, issues and review comments
from the repository the entry is named after; this one reads the one its remote names. An
entry fetched from `fork/app` and named `org/app` therefore holds `org/app`'s rows, and
cursors `org/app`'s reads moved. No row names its repository, so the two histories could not
be told apart once mixed: before such an entry's first read, `settle` deletes what it holds
and records the repository read from now on, and the reads start at the window's start.

It is for installations that ran such a build. Once none is left, this module and its calls
can go.
"""

from __future__ import annotations

import logging
from typing import Any, Final

from server.auth import machines
from server.code.app.index.entry_lock import EntryLockHeld, pass_lease
from server.core import governance_journal
from server.core.ch import get_client, own_write_reads
from server.workers import pass_context

logger = logging.getLogger("loom.workers.code_pr_history")

# The first build that reads by the remote. An older one would read by the name again, so
# nothing is deleted or read while one is live.
PR_HISTORY_SOURCE_MIGRATION: Final = 376
# The `code_index_state` key that names the repository an entry's history was read from,
# written only by the step: an entry without it was read from the repository of its name.
STATE_KEY: Final = "pr_history_source"
_CURSORS: Final = ("pr_cursor", "gh_items_cursor", "pr_backfill_date")


async def settle(cfg: Any, repo: Any) -> str:
    """'' once the entry's stored PR history is its remote's, so it may be read; else why it
    may not be read yet. An entry that is not read from GitHub was always read from its
    remote or its mirror. The record is written last: a step cut short is done again."""
    if cfg.pr_source != "github" or await _is_the_remotes(cfg, repo):
        return ""
    if not await machines.fleet_at(get_client(), PR_HISTORY_SOURCE_MIGRATION):
        return (
            f"{cfg.label}: PR history not read: it is collected again from {cfg.remote_repo} "
            "once every live Loom server runs this version"
        )
    org, ns = cfg.org, cfg.namespace
    try:
        async with pass_lease("code_pr_history_source", org, ns):
            # A replica that lags would show neither another process's record nor every row.
            with own_write_reads(), governance_journal.not_journalled("code.pr_history_source"):
                if await _is_the_remotes(cfg, repo):
                    return ""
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


async def _is_the_remotes(cfg: Any, repo: Any) -> bool:
    """Whether the stored history was read from the repository the remote names, compared as
    GitHub compares names, without case."""
    source = await repo.get_state(cfg.org, cfg.namespace, STATE_KEY) or cfg.repo
    return bool(source.lower() == cfg.remote_repo.lower())
