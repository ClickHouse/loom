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

The source changes in `settle` alone: once after an upgrade or a rollback, and after an
operator moves the entry's remote. What is made of the history is made over seconds or
minutes, so the source may change meanwhile, and one mechanism keeps the two apart:

- whatever stores something made of the history, or read from the code host for it, does so
  inside `held`: the entry's lease, which `settle` takes too, from a last check of the
  source to its last write. The read-back worker's reads last too long for that; `settle`
  takes the lease that worker holds over a trunk (`mining_lease`);
- whatever pairs the source with stored rows (a link, a citation, a position) reads both
  inside `steady`, which reads again when the source changed meanwhile.

It is for installations that ran such a build. Once none is left, this module and its calls
can go, and a citation names `display_repo` alone.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import Any, Final

from server.auth import machines
from server.code.app import run_links
from server.code.app.index import repo_registry
from server.code.app.index.entry_lock import EntryLockHeld, entry_lease_ttl_s, pass_lease
from server.code.domain.index.repos import configured_repos, repo_for_namespace
from server.core import governance_journal, leases
from server.core.ch import decision_reads, get_client, own_write_reads
from server.core.errors import BackendUnavailableError
from server.workers import pass_context

logger = logging.getLogger("loom.workers.code_pr_history")

# The first build that reads by the remote. An older one would read by the name again, so
# nothing is deleted or read while one is live.
PR_HISTORY_SOURCE_MIGRATION: Final = 421
# The `code_index_state` key that names the repository an entry's history was read from,
# written only by the step: an entry without it was read from the repository of its name.
STATE_KEY: Final = "pr_history_source"
_CURSORS: Final = ("pr_cursor", "gh_items_cursor", "pr_backfill_date")
# How long the step and a writer wait for the entry's lease. A writer holds it for a few
# inserts; one that finds the step running stores nothing and is made again later.
_WAIT_S = 10.0  # not a setting: a bound on inserts in flight
_READINGS: Final = 3  # not a setting: the source changes once per move of a remote


class SourceMoved(BackendUnavailableError):
    """The stored history is another repository's than the caller read, or is just being
    replaced: the caller stores nothing, and answers nothing made of the two."""


def mining_lease(org: str, ns: str) -> str:
    """The lease the read-back worker holds while it mines a trunk's decisions."""
    return f"code_pr_decisions:{org}:{ns}"


@contextlib.asynccontextmanager
async def lease(org: str, *namespaces: str) -> AsyncIterator[None]:
    """Hold the namespaces' histories as they are for the block: no step starts, none is
    running. `SourceMoved` when another process keeps one past `_WAIT_S`."""
    try:
        async with contextlib.AsyncExitStack() as stack:
            for ns in sorted(set(namespaces)):  # in one order, so that no two holders wait
                await stack.enter_async_context(
                    pass_lease("code_pr_history_source", org, ns, wait_s=_WAIT_S)
                )
            yield
    except EntryLockHeld as e:
        raise SourceMoved(f"{org}: another process holds a PR history: {e}") from e


@contextlib.asynccontextmanager
async def held(
    cfg: Any, repo: Any, read_from: str | None = None, *, branches: Sequence[Any] = ()
) -> AsyncIterator[None]:
    """Hold the entry's history (`lease`), and those of `branches`, for a block that stores
    what was made of them, from this check of their sources to the block's last write.
    `SourceMoved`, before anything is written, unless each is the repository its remote
    names, and the entry's `read_from`'s when given: the `source` a caller that did not
    `settle` first asked before it read. Nothing for an entry not read from GitHub, whose
    source never changes."""
    read = [c for c in (cfg, *branches) if c is not None and c.pr_source == "github"]
    if not read:
        yield
        return
    async with lease(read[0].org, *(c.namespace for c in read)):
        for c in read:
            now = await source(c, repo)
            if not _same(now, c.remote_repo) or (c is cfg and not _same(now, read_from or now)):
                raise SourceMoved(f"{c.label}: PR history not stored: it is now {now}'s")
        yield


async def steady[T](cfg: Any, repo: Any, read: Callable[[str], Awaitable[T]]) -> T:
    """`read`'s answer, given the repository (`source`) the rows it reads are of: made again
    when that changed while it read, `SourceMoved` when it keeps changing."""
    before = await source(cfg, repo)
    for _ in range(_READINGS):
        found = await read(before)
        after = await source(cfg, repo)
        if after == before:
            return found
        before = after
    raise SourceMoved(f"{cfg.label}: the PR history is being replaced: ask again")


async def settle(cfg: Any, repo: Any) -> str:
    """'' once the entry's stored PR history is its remote's, so it may be read; else why it
    may not be read yet. An entry that is not read from GitHub was always read from its
    remote or its mirror. `cfg` may be older than the registry, which is read again here: a
    caller with a remote the entry has left does not switch it back. The record is written
    last: a step cut short is done again."""
    if await settled(cfg, repo):
        return ""
    if not await machines.fleet_at(get_client(), PR_HISTORY_SOURCE_MIGRATION):
        return (
            f"{cfg.label}: PR history not read: it is collected again from {cfg.remote_repo} "
            "once every live Loom server runs this version"
        )
    org, ns = cfg.org, cfg.namespace
    try:
        async with (
            # Every entry of the remote: what their histories confirm stays (`unlink`).
            lease(org, ns, *(c.namespace for c in _of_one_remote(cfg))),
            leases.cluster_lease(mining_lease(org, ns), ttl_s=entry_lease_ttl_s(), wait_s=_WAIT_S),
        ):
            # A replica that lags would show neither another process's record nor every row,
            # and the rows counted decide what is deleted.
            with (
                own_write_reads(),
                decision_reads(),
                governance_journal.not_journalled("code.pr_history_source"),
            ):
                if not await repo_registry.read_registry():
                    return f"{cfg.label}: PR history not read: the registry could not be read"
                now = repo_for_namespace(org, ns)
                if now is None or not _same(now.remote_repo, cfg.remote_repo):
                    return f"{cfg.label}: PR history not read: its remote has changed"
                if await _is_the_remotes(cfg, repo):
                    return ""
                if not await _authors_kept(cfg, repo):
                    return f"{cfg.label}: PR history not read: its decisions are being rewritten"
                its_own = [c for c in _of_one_remote(cfg) if await settled(c, repo)]
                await run_links.unlink(cfg, repo, its_own)
                deleted = await repo.delete_pr_history(org, ns)
                await repo.delete_state_keys(org, ns, list(_CURSORS))
            pass_context.check_stop()
            await repo.set_state(org, ns, STATE_KEY, cfg.remote_repo)
    except (SourceMoved, leases.LeaseBusy):
        return f"{cfg.label}: PR history not read: another process holds it"
    logger.info(
        "code_pr_history: %s is read from %s from now on; %d rows read from another "
        "repository deleted",
        cfg.label,
        cfg.remote_repo,
        deleted,
    )
    return ""


def _of_one_remote(cfg: Any) -> list[Any]:
    """The configured entries of `cfg`'s org whose remote is `cfg`'s."""
    repo_id = run_links.repo_id_of_entry(cfg)
    return [
        c
        for c in configured_repos()
        if c.org == cfg.org and run_links.repo_id_of_entry(c) == repo_id
    ]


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
    return cited(await source(cfg, repo))


def cited(read_from: str) -> str:
    """`cited_repository` of the history read from the repository `read_from`."""
    return f"github.com/{read_from}".lower()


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
    repositories = {await cited_repository(cfg, repo), cited(cfg.remote_repo)}
    return await speaker_decisions.name_authors(cfg.org, cfg.namespace, repositories, authors)


async def source(cfg: Any, repo: Any) -> str:
    """The repository the stored history was read from: the one the entry is
    named after until a step has recorded another."""
    if cfg.pr_source != "github":
        return str(cfg.repo)
    with own_write_reads():  # another process's step ends with this row
        return str(await repo.get_state(cfg.org, cfg.namespace, STATE_KEY) or cfg.repo)


def _same(one: str, other: str) -> bool:
    """Whether two names are one GitHub repository's, which it compares without case."""
    return one.lower() == other.lower()


def ledger_remote(cfg: Any, read_from: str) -> str:
    """The remote a link to a change of the history read from `read_from` is built from
    (`pr_web_url`): the entry's own, or the one of the repository whose numbers it holds."""
    if cfg.pr_source != "github" or _same(read_from, cfg.remote_repo):
        return str(cfg.git_remote)
    return f"https://github.com/{read_from}.git"


async def _is_the_remotes(cfg: Any, repo: Any) -> bool:
    """Whether the stored history was read from the repository the remote names."""
    return _same(await source(cfg, repo), cfg.remote_repo)
