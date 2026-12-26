"""Apply the indexes other Loom instances ship.

`code.paths_ingest` stages a shipment for an entry whose `indexer` is `external`; this
loop applies each namespace's ready batches (every part stored, or the apply begun) in
the order they were created, through `server.code.app.index.paths_apply`. A batch larger
than a pass continues at its cursor in the next one.

Under ClickHouse alone the leader runs the loop, and a namespace's batches are applied
under its lease, which orders them: two copies of the loop can overlap (a lease handover,
two colours during a deploy). A pass lists the namespaces that hold a ready batch, the
oldest first, and under each one's lease reads its oldest ready batch again before it
takes it, so a batch that became ready meanwhile is taken in its turn and one another
worker settled is not taken at all.

A delta is refused when the index is not at the commit it follows, unless an older batch
of its namespace is ready: then it waits for the next pass, which takes the older batch
first. An older batch still a part short holds nothing back: a shipment's parts are
uploaded before the next shipment starts.

An org that takes no work on this cell (server/workers/registry.py) has nothing taken,
applied or failed: whether it takes work is asked before a namespace's lease is taken and
again before each batch, and its batches stay as they are until it is active again.

Under the Postgres authority a batch is a `code_paths` job (`pg_paths_jobs`) and every
workers pod runs the loop (`WorkerSpec.sharded`), claiming the due jobs of its shard
group's namespaces one at a time. The job's serial key, its namespace, replaces the
lease. A run makes the same checks on its job, applies it with every ClickHouse write
under the job's renewed lease, so an erasure that fences the job waits for its last
insert, and saves the cursor in the job. A run that stops without settling the batch (at
the budget, at a wait, or before the pass's deadline would cancel it) hands the job back
at its cursor. A batch whose runs ended `_ATTEMPTS` times without a hand-back (a lost
lease, a process that stopped) is failed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from server.auth.context import current_caller
from server.code.app.index import erasing, history_bound, repo_registry, shards
from server.code.app.index.paths_apply import apply_batch
from server.code.app.index.registry import ensure_registered
from server.code.domain.index.paths_jobs import KIND
from server.code.domain.index.repos import (
    RepoConfig,
    configured_repos,
    externally_indexed,
    repo_for_namespace,
)
from server.code.domain.index.state import SHIPMENT_CHAIN_KEY, IndexState, chain_of
from server.code.store.index import CodeRepo, pg_paths_jobs
from server.code.store.index.paths_staging import PathsBatch
from server.core import jobs, leases, org_registry, pg
from server.core.ch import sequential_reads
from server.core.errors import ValidationError, caller_text
from server.llm import customer
from server.observability import metrics_gauges
from server.workers import pass_context
from server.workers.status import record_pass, set_worker_identity

logger = logging.getLogger("loom.workers.code_paths_apply")

# not a setting: a first index is cut into passes of this length; the cursor continues it
MAX_PASS_SECONDS = 900.0
# The share of a pass in which a namespace may be visited, a batch read and a round
# started; the rest is for the round under way.
_START_SHARE = 0.75
# A namespace's apply lease: what orders its applies. A dead holder's lease expires.
_LEASE_TTL_S = 120  # not a setting: the lease takeover protocol between workers
# How many namespaces one read of the list returns. A pass reads the page after it
# once it has gone through this one.
# not a setting: a pass reads every page; this bounds the rows of one statement
_NAMESPACES_PER_PAGE = 150
# How many batches of one namespace a pass takes, applied or failed; the rest wait for
# the next pass. The loop reads the next batch from the store after each one.
# not a setting: the pass's budget paces the apply; this ends a loop the store feeds
_BATCHES_PER_PASS = 3
# The error of a batch that became complete after the apply of a later batch of its
# namespace had begun, as `code.paths_status` returns it.
_OVERTAKEN = (
    "VALIDATION_FAILED: index shipment refused: the batch was started before a shipment "
    "that is already applied or being applied; ship it again"
)
_UNOWNED = "VALIDATION_FAILED: the namespace has no externally indexed entry"
# Under the Postgres authority: a run's lease on its job, renewed before each write.
_LEASE_S = 120.0  # not a setting: what an erasure waits for a run's last insert
# A batch whose runs stopped this often before they ended is failed; a hand-back does not
# count, so a first index cut into any number of passes is not.
_ATTEMPTS = 3  # not a setting: a bound on the runs of one shipment
# A run hands its job back this long before the pass's deadline would cancel it, which
# would leave the job to its lease and count the run; a pass starts no entry's bound past
# that point either.
# not a setting: the hand-back, a cut round's last insert, one entry's bound or the
# backlog read fit in it
_PASS_END_S = 30.0
# How long a job that waits is left before a claim takes it again: the pass interval.
_WAIT_S = 60.0  # not a setting: the pass a ClickHouse-only batch waits
_STOPPED = (
    f"the apply stopped {_ATTEMPTS} times before it ended (its lease lost or its process stopped)"
)
# How many ready batches the backlog gauge counts before it stops counting.
_BACKLOG_CAP = 1000  # not a setting: a bound on one read; more says "at least"
_NO_WORK = "the org takes no work on this cell"
_PASS_ENDS = "the pass's deadline is near"
# Under the Postgres authority, the org the claim served last, across passes: the next
# claim starts past it.
_served_after: str | None = None
# The label of the entry whose history bound a pass resolved last, across passes: the next
# pass starts past it, so the entries a cut pass did not reach come first.
_bound_after = ""


@dataclass
class CodePathsApplyResult:
    batches_applied: int = 0
    batches_failed: int = 0
    paths: int = 0
    embedded: int = 0
    embed_stubs: int = 0
    partial: bool = False
    errors: list[str] = field(default_factory=list)


def apply_lease_name(org: str, ns: str) -> str:
    return f"code_paths_apply:{quote(org, safe='')}/{quote(ns, safe='')}"


async def run_pass() -> CodePathsApplyResult:
    result = CodePathsApplyResult()
    with record_pass("code_paths_apply") as rec:
        await _run(result)
        rec.outcome = {
            "batches_applied": result.batches_applied,
            "batches_failed": result.batches_failed,
            "paths": result.paths,
            "embedded": result.embedded,
            "embed_stubs": result.embed_stubs,
            "partial": result.partial,
        }
    return result


async def _run(result: CodePathsApplyResult) -> None:
    from server.code.app.index.repo_registry import refresh_db_repos

    stop_after = time.monotonic() + _START_SHARE * MAX_PASS_SECONDS
    # on the loop's clock, which the supervisor's deadline runs on
    cut_at = asyncio.get_running_loop().time() + MAX_PASS_SECONDS - _PASS_END_S
    await refresh_db_repos()  # an entry added a moment ago is known
    repo = CodeRepo()
    seen: set[tuple[str, str]] = set()
    refused = await org_registry.work_refused()
    if refused is None:
        pass  # the cell gate is shut: nothing is taken
    elif pg.enabled():
        await _run_jobs(result, refused, stop_after, cut_at)
    else:
        async with contextlib.aclosing(_listed(repo, refused)) as listed:
            async for pair in listed:
                if time.monotonic() >= stop_after:
                    result.partial = True  # what the list names from here waits
                    break
                if pair not in seen:  # a later page can name a namespace again (`_listed`)
                    seen.add(pair)
                    await _visit(repo, *pair, refused, result, stop_after)
    await _read_backlog(repo, refused)
    await _publish_bounds(repo, refused, cut_at)


async def _read_backlog(repo: CodeRepo, refused: list[str] | None) -> None:
    """Read the ready batches into the backlog gauges: the batch rows under ClickHouse
    alone, the `code_paths` jobs under the Postgres authority. The batches of an org that
    takes no work on this cell, or whose model calls are switched off, are left out: they
    wait for the org's state to change, and no workers pod can apply them. A read that
    fails leaves the last reading, which ages out of the export."""
    try:
        idle = sorted({*(refused or []), *await customer.switched_off_orgs()})
        if pg.enabled():
            pending, oldest = await pg_paths_jobs.backlog(_BACKLOG_CAP, idle)
        else:
            with sequential_reads():
                pending, oldest = await repo.ready_paths_backlog(_BACKLOG_CAP, idle)
    except Exception as e:  # noqa: BLE001 — a gauge reading never fails the pass
        logger.warning("code_paths_apply: backlog not read: %s", e)
        return
    metrics_gauges.set_code_paths_apply_backlog(min(pending, _BACKLOG_CAP), oldest)


async def _listed(repo: CodeRepo, refused: list[str]) -> AsyncGenerator[tuple[str, str], None]:
    """The namespaces that hold a ready batch, the one with the oldest ready batch first,
    a page at a time; the `refused` orgs' are not named. A later page can name a namespace
    again by a younger batch once the pass applied its oldest one."""
    after: PathsBatch | None = None
    while True:
        page = await repo.pending_paths_batches(
            namespaces=_NAMESPACES_PER_PAGE, after=after, refused=refused
        )
        for row in page:
            yield str(row["org"]), str(row["namespace"])
        if len(page) < _NAMESPACES_PER_PAGE:
            return
        after = page[-1]


async def _visit(
    repo: CodeRepo,
    org: str,
    ns: str,
    refused: list[str],
    result: CodePathsApplyResult,
    stop_after: float,
) -> None:
    """One namespace of a pass. What ends its visit early is the namespace's own, and
    the pass goes on with the next one."""
    pass_context.set_namespace(ns)
    set_worker_identity("code_paths_apply", org=org, namespace=ns)
    try:
        await _apply_namespace(repo, org, ns, refused, result, stop_after)
    except customer.HOLDS:
        return  # the org's model calls are held: its batches wait
    except leases.LeaseLost:
        logger.warning("code_paths_apply: lease of %s/%s lost; its batches wait", org, ns)
    except Exception as e:  # one namespace must not stop the others
        logger.exception("code_paths_apply: %s/%s failed", org, ns)
        result.errors.append(f"{org}/{ns}: {type(e).__name__}")
        pass_context.note_failure(e, ns)


async def _take_lease(org: str, ns: str) -> leases.Lease | None:
    """The namespace's apply lease; None while another worker holds it, and when the
    lease store cannot be asked, which is logged. Either way the namespace's batches
    wait for the next pass: none is applied or failed without the lease."""
    name = apply_lease_name(org, ns)
    try:
        return await leases.take(name, ttl_s=_LEASE_TTL_S)
    except leases.LeaseUnavailable as e:
        logger.warning("code_paths_apply lease %s: %s; its batches wait", name, e.__cause__ or e)
        return None


async def _next_ready(repo: CodeRepo, org: str, ns: str, refused: list[str]) -> PathsBatch | None:
    """The namespace's oldest ready batch as its row is now, read under the namespace's
    lease before each batch a pass takes: an older batch may have become ready since the
    list was read, and another worker may have applied the one it named (a complete
    snapshot applied again would take the index back to its commit). None for none."""
    with sequential_reads():
        ready = await repo.pending_paths_batches(org, ns, refused=refused)
    return ready[0] if ready else None


async def _overtaken(repo: CodeRepo, batch: PathsBatch) -> bool:
    """Whether the apply of a batch that `batch`'s namespace created after it has begun.
    A batch that lacks a part is passed over, so one created earlier can become complete
    later. Applied then, a complete snapshot would take the head back behind an applied
    batch, or rewrite paths that a half-applied one has written and does not visit
    again."""
    org, ns = str(batch["org"]), str(batch["namespace"])
    with sequential_reads():
        return await repo.later_paths_batch_begun(org, ns, batch["created_at"])


async def _fail_unowned(
    repo: CodeRepo, org: str, ns: str, refused: list[str], result: CodePathsApplyResult
) -> None:
    """Fail the batches of a namespace that has no externally indexed entry any more,
    under its lease, each as its row is then. The entry's state is left as it is: a batch
    it names as unfinished keeps the rounds it applied under that name."""
    for _ in range(_BATCHES_PER_PASS):
        if not org_registry.takes_work(org, refused):
            return  # its org was suspended since the visit began: the rest waits
        batch = await _next_ready(repo, org, ns, refused)
        if batch is None or not org_registry.takes_work(org, refused):
            return  # none left, or its org was suspended while the batch was read
        await repo.write_paths_batch(batch, status="failed", error=_UNOWNED)
        result.batches_failed += 1


async def _apply_owned(
    repo: CodeRepo,
    cfg: RepoConfig,
    refused: list[str],
    result: CodePathsApplyResult,
    stop_after: float,
) -> None:
    """Apply an entry's ready batches oldest first, reading the oldest again after each
    one. A batch that is cut by the budget, has to wait or is read a second time (its row
    could not be settled) ends the namespace for this pass: the batches after it follow
    its commit. A batch a later one has overtaken is failed on its row alone."""
    org, ns = cfg.org, cfg.namespace
    counters: dict[str, int] = {}
    if not org_registry.takes_work(org, refused):
        return  # suspended while the lease and the entry were read: nothing is written
    await ensure_registered(cfg)
    taken: set[str] = set()
    for _ in range(_BATCHES_PER_PASS):
        if time.monotonic() >= stop_after:
            result.partial = True  # the batches not read wait for the next pass
            break
        if not org_registry.takes_work(org, refused):
            break  # its org was suspended since the visit began: the rest waits
        batch = await _next_ready(repo, org, ns, refused)
        if batch is None or str(batch["batch_id"]) in taken:
            break
        overtaken = await _overtaken(repo, batch)
        if not org_registry.takes_work(org, refused):
            break  # its org was suspended while the batch was read: it stays as it is
        taken.add(str(batch["batch_id"]))
        if overtaken:
            await repo.write_paths_batch(batch, status="failed", error=_OVERTAKEN)
            result.batches_failed += 1
            continue
        with customer.for_org(org, namespace=ns, subject=current_caller()[0]):
            outcome = await apply_batch(repo, cfg, batch, stop_after=stop_after, counters=counters)
        result.batches_applied += outcome == "applied"
        result.batches_failed += outcome == "failed"
        result.partial = result.partial or outcome == "partial"
        if outcome in ("partial", "waiting"):
            break
    _count(result, counters)


def _count(result: CodePathsApplyResult, counters: dict[str, int]) -> None:
    """Add what the applies counted (`apply_batch`'s `counters`) to the pass's result."""
    result.paths += counters.get("paths", 0)
    result.embedded += counters.get("embedded", 0)
    result.embed_stubs += counters.get("embed_stubs", 0)


async def _entry_now(org: str, ns: str) -> tuple[RepoConfig | None, bool]:
    """(the namespace's externally indexed entry, whether the answer may be acted on).
    This process's registry snapshot can be `code_repos_refresh_seconds` older than an
    entry that was added, or turned external, a moment ago, and another replica may have
    taken a shipment for it already. So before the namespace is said to have no such
    entry the registry is read now. When that read fails the answer is (None, False):
    no batch is failed on a snapshot that may be behind."""
    cfg = repo_for_namespace(org, ns)
    if externally_indexed(cfg):
        return cfg, True
    if not await repo_registry.read_registry():
        return None, False
    cfg = repo_for_namespace(org, ns)
    return (cfg if externally_indexed(cfg) else None), True


async def _apply_namespace(
    repo: CodeRepo,
    org: str,
    ns: str,
    refused: list[str],
    result: CodePathsApplyResult,
    stop_after: float,
) -> None:
    """One namespace's ready batches, under its lease: applied for an entry another
    Loom instance indexes, and failed for a namespace that has no such entry any more
    (`_entry_now`). The entry and the batches are read under the lease. Nothing is done
    for an org that takes no work (`org_registry.takes_work`): no lease is taken and no
    batch read."""
    if not org_registry.takes_work(org, refused):
        return  # its org is not active on this cell: its batches wait as they are
    if await erasing.being_erased(org, ns):
        return  # nothing is written: the purge deletes its batches
    lease = await _take_lease(org, ns)
    if lease is None:
        return  # another worker is applying it, or the lease store did not answer
    async with lease.renewed():
        cfg, known = await _entry_now(org, ns)
        if cfg is None:
            if known:
                await _fail_unowned(repo, org, ns, refused, result)
        elif not await customer.switched_off(org):
            # new chunks are embedded: the batches wait while its model calls are off
            await _apply_owned(repo, cfg, refused, result, stop_after)


@dataclass(frozen=True)
class _End:
    """How a run ends its job: `done`, `failed` for good with `text`, or handed `back`
    with `text` as its reason, due again `delay_s` from now."""

    how: Literal["done", "failed", "back"]
    text: str = ""
    delay_s: float = _WAIT_S


async def _run_jobs(
    result: CodePathsApplyResult, refused: list[str], stop_after: float, cut_at: float
) -> None:
    """Claim and run due `code_paths` jobs of the namespaces this pod's shard group holds
    (`shards.claim_scope`), one at a time, until none is due or the pass's budget is
    spent. A job claimed a second time in a pass (handed back and due again at once) is
    handed back unrun and ends the pass, so no pass loops on one job."""
    global _served_after
    seen: set[UUID] = set()
    loop = asyncio.get_running_loop()
    while True:
        if time.monotonic() >= stop_after or loop.time() >= cut_at:
            result.partial = True  # the jobs not claimed wait for the next pass
            return
        pass_context.check_stop()
        org, taken = await jobs.claim(
            KIND,
            limit=1,
            lease_s=_LEASE_S,
            after=_served_after,
            refused=refused,
            namespaces=shards.claim_scope(),
        )
        if org is not None:
            _served_after = org
        if not taken:
            return
        job = taken[0]
        if job.id in seen:
            await _end(job, _End("back", "claimed twice in one pass", 0))
            return
        seen.add(job.id)
        await _run_job(job, refused, result, stop_after, cut_at)


async def _run_job(
    job: jobs.Job,
    refused: list[str],
    result: CodePathsApplyResult,
    stop_after: float,
    cut_at: float,
) -> None:
    """Run one claimed job under its renewed lease and end it under its token. A run
    still under way at `cut_at` (the loop's clock), shortly before the pass's deadline,
    is cancelled there and hands the job back. A run that loses the job (an erasure fenced
    it, its renewals failed) leaves it to its lease."""
    pass_context.set_namespace(job.namespace)
    set_worker_identity("code_paths_apply", org=job.org, namespace=job.namespace)
    if job.attempts - int(job.payload.get("handed_back") or 0) > _ATTEMPTS:
        if not org_registry.takes_work(job.org, refused):
            await _end(job, _End("back", _NO_WORK))  # failed once its org takes work again
            return
        result.batches_failed += 1
        await _end(job, _End("failed", caller_text(ValidationError(_STOPPED))))
        return
    try:
        async with jobs.renewed(job, _LEASE_S) as held:
            try:
                async with asyncio.timeout_at(cut_at):
                    end = await _settle(held, refused, result, stop_after)
            except TimeoutError:
                # a round longer than the rest of the pass: the next free pod continues it
                result.partial = True
                end = _End("back", _PASS_ENDS, 0)
            held.stop()
            await _end(held.job, end)
    except jobs.JobLost:
        logger.info("code_paths_apply: job %s lost its claim (fenced, or not renewed)", job.id)


async def _end(job: jobs.Job, end: _End) -> None:
    try:
        if end.how == "done":
            await jobs.complete(job)
        elif end.how == "failed":
            await jobs.fail(job, end.text[:500])
        else:
            await pg_paths_jobs.hand_back(job, end.text, delay_s=end.delay_s)
    except jobs.JobLost:
        logger.info("code_paths_apply: job %s lost its claim before it ended", job.id)


async def _settle(
    held: jobs.Held, refused: list[str], result: CodePathsApplyResult, stop_after: float
) -> _End:
    """What a run does with its job: the checks a namespace's visit makes, in their order,
    then the apply of the job's batch (`pg_paths_jobs.JobBatches`). A suspended org's job,
    and one an error outside the apply stopped, is handed back rather than failed."""
    job = held.job
    org, ns = job.org, job.namespace
    try:
        if not org_registry.takes_work(org, refused):
            return _End("back", _NO_WORK)
        if await erasing.being_erased(org, ns):
            return _End("back", "the namespace is being erased")
        cfg, known = await _entry_now(org, ns)
        if cfg is None:
            if not known:
                return _End("back", "the registry was not read")
            if not org_registry.takes_work(org, refused):
                return _End("back", _NO_WORK)
            result.batches_failed += 1
            return _End("failed", _UNOWNED)
        if await customer.switched_off(org):
            return _End("back", "the org's model calls are switched off")
        overtaken = await pg_paths_jobs.overtaken(job)
        if not org_registry.takes_work(org, refused):
            return _End("back", _NO_WORK)
        if overtaken:
            result.batches_failed += 1
            return _End("failed", _OVERTAKEN)
        await ensure_registered(cfg)
        job_batch = pg_paths_jobs.JobBatches(held, _LEASE_S)
        counters: dict[str, int] = {}
        with customer.for_org(org, namespace=ns, subject=current_caller()[0]):
            batch = await job_batch.batch()
            outcome = await apply_batch(
                job_batch.index,
                cfg,
                batch,
                batches=job_batch,
                stop_after=stop_after,
                counters=counters,
            )
        _count(result, counters)
        if outcome == "applied":
            result.batches_applied += 1
            return _End("done")
        if outcome == "failed":
            result.batches_failed += 1
            return _End("failed", job_batch.ended[1] if job_batch.ended else "")
        if outcome == "partial":
            result.partial = True
            return _End("back", "the pass's budget is spent", 0)
        # the next claim takes an older ready batch first, once it is due
        older = await pg_paths_jobs.older_ready(held.job)
        return _End("back", "the apply waits", _WAIT_S if older is None else older.due_in_s)
    except customer.HOLDS:
        return _End("back", "the org's model calls are held")
    except jobs.JobLost:
        raise
    except Exception as e:  # one job must not stop the others
        logger.exception("code_paths_apply: job %s of %s/%s failed", job.id, org, ns)
        result.errors.append(f"{org}/{ns}: {type(e).__name__}")
        pass_context.note_failure(e, ns)
        return _End("back", type(e).__name__)


def _shipped_chain(state: IndexState) -> list[tuple[str, int]]:
    """The first-parent chain the entry's last applied shipment carried, from the state
    row the apply keeps it in (the batch row expires). Empty before a shipment, and when
    the row is of another commit than the indexed head or holds no chain."""
    row = state.get(SHIPMENT_CHAIN_KEY) or {}
    head = str((state.get("git_head") or {}).get("value") or "")
    return chain_of(str(row.get("detail") or "")) if head and row.get("value") == head else []


async def _publish_bounds(repo: CodeRepo, refused: list[str] | None, cut_at: float) -> None:
    """Resolve again where each externally indexed entry's head sits in the merged-PR
    ledger, from the chain of the shipment it last applied: the ledger can gain the
    head's own change after the shipment, and the built-in pass resolves the bound
    every pass for the same reason. Only for the orgs that take work, and on a workers
    pod only for the entries it owns (`shards.owned`), so each entry is resolved once a
    pass across the pods: one state read, and for an entry that has a chain an erasure
    check and a ledger read. No entry is started at or past `cut_at` (the loop's clock),
    shortly before the pass's deadline: the next pass starts with the entries left, past
    the one this pass resolved last (`_bound_after`)."""
    global _bound_after
    loop = asyncio.get_running_loop()
    external = [c for c in configured_repos() if externally_indexed(c)]
    owned = sorted(await shards.owned(external), key=lambda c: c.label)
    start = next((i for i, c in enumerate(owned) if c.label > _bound_after), 0)
    entries = list(org_registry.taken(owned[start:] + owned[:start], refused, lambda c: c.org))
    for done, cfg in enumerate(entries):
        if loop.time() >= cut_at:
            logger.info(
                "code_paths_apply: the pass's deadline is near; %d history bounds wait for "
                "the next pass",
                len(entries) - done,
            )
            return
        try:
            # another pod's apply may have moved the head a moment ago
            with sequential_reads():
                state = await repo.all_state(cfg.org, cfg.namespace)
            chain = _shipped_chain(state)
            if chain and not await erasing.being_erased(cfg.org, cfg.namespace):
                await history_bound.publish_shipped(cfg, repo, chain, state=state)
        except Exception as e:  # noqa: BLE001 — an advisory row never fails the pass
            logger.warning("code_paths_apply: bound of %s not resolved: %s", cfg.label, e)
        _bound_after = cfg.label
