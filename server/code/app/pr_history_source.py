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
before the window. Before a rollback the operator has the entry's history deleted
(`hand_back`), since the older build takes every stored row for one of the entry's name.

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
from server.core import governance_journal, instances, leases
from server.core.ch import decision_reads, get_client, own_write_reads
from server.core.errors import BackendUnavailableError
from server.workers import pass_context

logger = logging.getLogger("loom.workers.code_pr_history")

# The first build that reads by the remote. An older one would read by the name again, so
# nothing is deleted or read while one is live.
PR_HISTORY_SOURCE_MIGRATION: Final = 428
# The `code_index_state` key that names the repository an entry's history was read from,
# written with each replacement: an entry without it was read from the repository of its name.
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
        raise SourceMoved("another process holds the PR history") from e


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
    caller with a remote the entry has left does not switch it back."""
    if await settled(cfg, repo):
        return ""
    if not await machines.fleet_at(get_client(), PR_HISTORY_SOURCE_MIGRATION):
        return (
            f"{cfg.label}: PR history not read: it is collected again from {cfg.remote_repo} "
            "once every live Loom server runs this version"
        )
    try:
        async with _replacing(cfg):
            if not await repo_registry.read_registry():
                return f"{cfg.label}: PR history not read: the registry could not be read"
            now = repo_for_namespace(cfg.org, cfg.namespace)
            if now is None or not _same(now.remote_repo, cfg.remote_repo):
                return f"{cfg.label}: PR history not read: its remote has changed"
            if await _is_the_remotes(cfg, repo):
                return ""
            if not await _authors_kept(cfg, repo):
                return f"{cfg.label}: PR history not read: its decisions are being rewritten"
            if _same(await source(cfg, repo), cfg.repo):
                await run_links.take_back(cfg, repo, _of_one_remote(cfg))
            await _replace(cfg, repo, cfg.remote_repo)
    except (SourceMoved, leases.LeaseBusy):
        return f"{cfg.label}: PR history not read: another process holds it"
    return ""


async def hand_back(cfg: Any, repo: Any) -> tuple[bool, str]:
    """The step the other way, before a rollback to a build that reads by the name
    (`loom code pr-history-hand-back`): whether the entry now holds nothing read from a
    repository of another name, and what was deleted or why it was not. That build takes every
    stored row for one of the entry's name: its person erasure would purge the decision of
    another author's PR of the same number, and its read-back worker cite the wrong
    repository. The decisions stay, each with the author this build wrote on its edge
    (`may_be_replaced`). Refused while a process of this build is live, whose next pass
    would undo it."""
    if _same(read_from := await source(cfg, repo), cfg.repo):
        return True, f"{cfg.label}: nothing to delete"
    live = await instances.read_live(get_client(), all_deployments=True)
    if any(instances.every_row_at([r], PR_HISTORY_SOURCE_MIGRATION) for r in live):
        return False, f"{cfg.label}: PR history kept: stop every Loom process of this version first"
    try:
        async with _replacing(cfg):
            deleted = await _replace(cfg, repo, cfg.repo)
    except (SourceMoved, leases.LeaseBusy):
        return False, f"{cfg.label}: PR history kept: another process holds it"
    return True, f"{cfg.label}: {deleted} rows of {read_from}'s PR history deleted"


@contextlib.asynccontextmanager
async def _replacing(cfg: Any) -> AsyncIterator[None]:
    """What a block that replaces the entry's history holds: the leases of every entry of its
    remote, whose resolvers write the same runs' links, and the read-back worker's."""
    org, ns = cfg.org, cfg.namespace
    async with (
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
            yield


async def _replace(cfg: Any, repo: Any, read_from: str) -> int:
    """Delete the stored history, record that the next one is `read_from`'s, and answer the
    rows deleted. The record is written last: a step cut short is done again."""
    deleted: int = await repo.delete_pr_history(cfg.org, cfg.namespace)
    await repo.delete_state_keys(cfg.org, cfg.namespace, list(_CURSORS))
    pass_context.check_stop()
    await repo.set_state(cfg.org, cfg.namespace, STATE_KEY, read_from)
    logger.info(
        "code_pr_history: %s is read from %s from now on; %d rows read from another "
        "repository deleted",
        cfg.label,
        read_from,
        deleted,
    )
    return deleted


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
    """Whether rows read from the entry's own remote may be deleted: at a rollback
    (`hand_back`), for an entry named apart from its GitHub remote. A decision mined for one
    keeps its PR's author on its edge from the start."""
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
    edge; False when another writer moved an edge meanwhile, so the step is done again. The
    rows are all `source`'s, since each change of it deletes the rows before (`_replace`):
    that, not the PR's number and merge time, says whose they are, and an edge citing any
    other repository is left as it is."""
    from server.memory.app import speaker_decisions  # memory/app imports code/app

    async def authors(numbers: list[int]) -> dict[speaker_decisions.Change, str]:
        found: dict[speaker_decisions.Change, str] = await repo.pr_authors(
            cfg.org, cfg.namespace, numbers
        )
        return found

    return await speaker_decisions.name_authors(
        cfg.org, cfg.namespace, await cited_repository(cfg, repo), authors
    )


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


def is_the_remotes(cfg: Any, read_from: str) -> bool:
    """Whether a history read from `read_from` (`source`) is of the entry's remote."""
    return cfg.pr_source != "github" or _same(read_from, cfg.remote_repo)


def ledger_remote(cfg: Any, read_from: str) -> str:
    """The remote a link to a change of the history read from `read_from` is built from
    (`pr_web_url`): the entry's own, or the one of the repository whose numbers it holds."""
    if is_the_remotes(cfg, read_from):
        return str(cfg.git_remote)
    return f"https://github.com/{read_from}.git"


async def _is_the_remotes(cfg: Any, repo: Any) -> bool:
    """Whether the stored history was read from the repository the remote names."""
    return _same(await source(cfg, repo), cfg.remote_repo)
