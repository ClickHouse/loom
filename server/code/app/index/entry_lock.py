"""Per-entry exclusion for the compiler-tier passes.

A full re-index (code_scip_full, `loom code scip-full`) and a delta pass
(code_scip_delta, `loom code scip-delta`, `run_python_delta.sh`) all move one
entry's checkout and write its watermarks, so two of them must never work on the
same entry at once. Different entries are independent and may run side by side.
The Python entry points take the lock themselves; a harness run by hand goes
under `loom code entry-lock --org ORG --namespace NS -- <command>`.

Two locks, taken in this order:

- The host's: a lock file per entry, `<code_scip_lock_dir>/scip.<org>.<namespace>.lock`
  (both names percent-encoded, dots included, so the name is unambiguous), a
  whole-file `flock(2)`, which keeps one host's passes apart. The kernel drops
  it when the holder exits.
- The deployment's: the lease `scip_entry:<org>/<namespace>` (`server.core.leases`),
  so two hosts never run one entry at once. It is renewed while held and expires
  `entry_lease_ttl_s()` after its holder dies. When it cannot be taken (ClickHouse or
  Keeper unreachable) the pass fails: the host's file alone excludes nothing on
  another host.

A holder counts the lease lost half the TTL after its last renewal, a pause included,
before another host can take it over; the block is then cancelled and `EntryLockLost`
raised. Every publishing write of a pass calls `check_held()` first, so a pass that lost
its lease writes nothing more, even before the cancellation reaches it: inside the block
every write of the code store checks it before each attempt the ClickHouse client sends,
a retry's included (`server.code.store.index.base.write_fence`), and a pass checks it
before a compound write; the `entry-lock` wrapper kills its command's process group. No
write carries a fencing token: an attempt already sent lands, and has the other half of
the TTL to do so, at least one and a half times the write timeout (`entry_lease_ttl_s`).
The wrapper hands its command the lease's holder (`HOLDER_ENV`); an upload that names it
(`code.scip_ingest`'s `entry_lease_holder`) is refused once another holder has the
entry, so a batch completes only while its pass held the lease.

The ingest pass holds an entry's lease the same way in both modes, without the host's
file (`fenced`): the lease `code.refresh` takes, `code_refresh:<org>/<namespace>`. In
Postgres mode the other code passes do too (`pass_lease`): the Python, TypeScript and Go
tiers take `code_tier:<tier>:<org>/<namespace>`, and the PR history pass
`code_pr_history:<org>/<namespace>`.

Inside whichever of these it holds, every compiler-tier pass, in both modes, also holds
its checkout's own lock file (`git_locks`), which the git jobs it starts inherit: a
lease says which process writes the entry's rows, not that no git of another process
still runs in the host directory.

The memory link worker's queue lease, `code_links/queue`, takes this TTL and this fence for
its cursors (`server.memory.app.code_links.queue_lease`); an erasure waits for it, so the
TTL also bounds how long a killed worker holds an erasure up.

A tier's native pass and an uploaded batch of the tier never write the entry's compiler
rows at once, in one process or on two hosts: each holds the lease
`scip_rows:<watermark>:<org>/<namespace>` while it writes them, every take a holder of
its own. The pass takes it at its first apply, or its first read of the marks when it
applies nothing (a Go full run, before its read of the files with compiler rows, after
its build), waiting while a batch holds it, and holds it to the end of its run
(`tier_rows`); the batch takes it without waiting, from its apply through its move, and
stays pending while a pass holds it (`batch_held`). Neither takes the entry's own lease,
which the `entry-lock` wrapper holds while its upload's batch applies, nor a pass's
`code_tier:` lease. The rows lease expires and renews as the entry's does; a write in the
pass's block checks it beside the entry lease the pass holds (`check_held`), and a lost
one cancels the block. A pass whose claim finds the watermark moved since it read it, by
a batch that published while it built, or a batch of the tier whose apply began and whose
move has not landed, applies, marks and moves nothing (`BuildSuperseded`, `BatchPending`).

`python -m server.cli code scip-lock-path --org ORG --namespace NS` prints the
file's path.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple
from urllib.parse import quote

from server.code.app.index.repo_modes import open_lock_file, prepare_lock_file
from server.code.store.index.base import write_fence
from server.core import leases
from server.core.file_lock import lock_exclusive
from server.settings import settings

if TYPE_CHECKING:
    from server.code.domain.index.compiler_tiers import MovedAttempt
    from server.code.domain.index.state import StateEntry
    from server.code.store.index import CodeRepo

logger = logging.getLogger("loom.code_index.entry_lock")

# The shortest TTL of an entry lease (`entry_lease_ttl_s`).
_MIN_LEASE_TTL_S = 180.0  # not a setting: the lease takeover protocol between replicas
# The environment variable the `entry-lock` wrapper hands its command the holder in.
HOLDER_ENV = "LOOM_ENTRY_LEASE_HOLDER"
# How often a waiting pass retries the host's lock file, or the rows lease of its tier a
# batch holds (`claim_tier_rows`).
_POLL_S = 1.0


def entry_lease_ttl_s() -> float:
    """How long after its last renewal a dead holder's entry lease is taken over: three
    times the write timeout (`ch_timeout_write_s`), 180 s at least. The holder counts the
    lease lost at half of that, and a fenced write checks it before each attempt, a
    retry's included, so an attempt sent just before has the other half, one and a half
    times the write timeout, to land before a takeover. A write timeout of 0 sets no bound
    for any TTL to outlast; the TTL is then 180 s."""
    return max(_MIN_LEASE_TTL_S, 3 * float(settings.ch_timeout_write_s))


class EntryLockHeld(Exception):
    """Another pass holds this entry's lock (non-blocking mode only), or another holder
    the rows lease of one of its tiers (`batch_held`); `what` names which."""

    def __init__(
        self, org: str, namespace: str, path: Path | str, *, what: str = "entry lock"
    ) -> None:
        super().__init__(f"{org}/{namespace}: {what} held ({path})")
        self.org = org
        self.namespace = namespace
        self.path = path


class EntryLockUnavailable(Exception):
    """A deployment-wide lease could not be taken (ClickHouse or Keeper unreachable, a
    refused statement): not known to be held. For the entry's lease the pass is an
    error, not a skip, and does not run. A tier's rows lease leaves a batch pending
    (`batch_held`), and a pass retries it, an error once the store has not answered for a
    lease's TTL (`claim_tier_rows`)."""


class EntryLockLost(Exception):
    """A lease a holder writes under was lost while it was held: an entry's, a tier's rows
    lease (`tier_rows`, `batch_held`) or the memory link worker's, which the message names.
    Another process may do its work now, so the holder writes nothing further."""

    def __init__(self, name: str) -> None:
        super().__init__(f"lease {name} lost")


class OrderUnread(Exception):
    """A read of the entry's mirror an uploaded batch needs failed (a git call that timed
    out, a mirror git could not read): before it applies, the mirror's probe for its
    commit, its order against the later commit its tier's watermark names
    (`scip_delta.watermark_past`) or the window between the watermark and its base
    (`scip_delta.window_unbuilt`); while a late batch applies, which of its files' rows a
    later build wrote (`scip_delta._written_past`), after its earlier rounds may have
    written rows, which it then marks stale (`scip_apply._keep_stale`). The batch stays
    pending for a pass whose read works, as applied unread it could rewrite what a later
    build or a late batch of its commit left, or vouch for files its build did not
    compile."""


def current_holder() -> str:
    """The holder of the enclosing fenced block's lease ('' outside one)."""
    lease = _current.get()
    return lease.holder if lease is not None else ""


def check_held() -> None:
    """Raise `EntryLockLost`, naming the lease, when the lease of the enclosing fenced
    block (`entry_lock`, `pass_lease`, `fenced`, or a batch's rows lease, `batch_held`)
    was lost, or the rows lease the native pass the current task runs claimed
    (`claim_tier_rows`). No store call; outside both, nothing."""
    lease = _current.get()
    claim = _claim.get()
    for held in (lease, claim.lease if claim is not None else None):
        if held is not None and not held.held:
            raise EntryLockLost(held.name)


def _part(name: str) -> str:
    return quote(name, safe="").replace(".", "%2E")


def entry_lock_path(org: str, namespace: str) -> Path:
    """The lock file for one configured entry (relative settings resolve
    against the working directory, as the checkout paths do)."""
    return Path(settings.code_scip_lock_dir) / f"scip.{_part(org)}.{_part(namespace)}.lock"


def entry_lease_name(org: str, namespace: str) -> str:
    return f"scip_entry:{_part(org)}/{_part(namespace)}"


def rows_lease_name(watermark: str, org: str, namespace: str) -> str:
    """The lease a native pass and an uploaded batch hold while they write the entry's
    compiler rows of the tier whose watermark is `watermark` (`tier_rows`, `batch_held`)."""
    return f"scip_rows:{watermark}:{_part(org)}/{_part(namespace)}"


async def _acquire(path: Path, *, wait: bool) -> int | None:
    """Open and lock `path`; the fd, or None when non-blocking and held. A wait
    polls, so a cancelled one holds nothing."""
    mode = await asyncio.to_thread(prepare_lock_file, str(path))
    fd = open_lock_file(path, mode)
    try:
        while True:
            try:
                lock_exclusive(fd)
                return fd
            except BlockingIOError:
                if not wait:
                    os.close(fd)
                    return None
                await asyncio.sleep(_POLL_S)
    except BaseException:
        os.close(fd)
        raise


# The lease of the fenced block the current task is in (`fenced`).
_current: contextvars.ContextVar[leases.Lease | None] = contextvars.ContextVar(
    "loom_entry_lease", default=None
)


async def _take_lease(
    org: str, namespace: str, *, wait: bool, name: str = "", kind: str = "entry"
) -> leases.Lease:
    """The entry's deployment-wide lease (`name`, by default its `scip_entry:` lease), its
    errors naming it a `kind` lease. `EntryLockHeld` when another process holds it,
    `EntryLockUnavailable` when it could not be taken."""
    name = name or entry_lease_name(org, namespace)
    try:
        lease = await leases.take(
            name,
            ttl_s=entry_lease_ttl_s(),
            wait_s=settings.code_entry_lock_wait_s if wait else 0.0,
            poll_s=2.0,
            poll_max_s=30.0,
        )
    except leases.LeaseUnavailable as e:
        raise EntryLockUnavailable(f"{kind} lease {name}: {e.__cause__ or e}") from e
    if lease is None:
        held = "entry lock" if kind == "entry" else f"{kind} lease"
        raise EntryLockHeld(org, namespace, name, what=held)
    return lease


@contextlib.contextmanager
def fenced(lease: leases.Lease | None) -> Iterator[None]:
    """Run the block with `check_held()` checking `lease`, before every write of the code
    store included; None fences nothing."""
    if lease is None:
        yield
        return
    token = _current.set(lease)
    fence = write_fence.set(check_held)
    try:
        yield
    finally:
        with contextlib.suppress(ValueError):  # reset from another context
            write_fence.reset(fence)
        with contextlib.suppress(ValueError):
            _current.reset(token)


# The entry leases the running pass holds, by (org, namespace) (`fencing`).
_held: contextvars.ContextVar[Mapping[tuple[str, str], leases.Lease] | None] = (
    contextvars.ContextVar("loom_held_entry_leases", default=None)
)


@contextlib.contextmanager
def fencing(held: Mapping[tuple[str, str], leases.Lease]) -> Iterator[None]:
    """Run the block with `entry_fenced` fencing each entry `held` names by its lease: for
    a pass that holds the leases of many entries and runs their units in turn."""
    token = _held.set(held)
    try:
        yield
    finally:
        _held.reset(token)


def entry_fenced(org: str, namespace: str) -> contextlib.AbstractContextManager[None]:
    """`fenced` by the entry's lease the enclosing `fencing` holds; nothing without one."""
    held = _held.get()
    return fenced(held.get((org, namespace)) if held else None)


@contextlib.asynccontextmanager
async def _renewed(lease: leases.Lease) -> AsyncIterator[None]:
    """Hold `lease` renewed for the block, released after; once it is lost the block is
    cancelled and `EntryLockLost` raised."""
    try:
        async with lease.renewed():
            yield
    except leases.LeaseLost as e:
        raise EntryLockLost(lease.name) from e


@contextlib.asynccontextmanager
async def _holding(lease: leases.Lease) -> AsyncIterator[None]:
    """Hold `lease` renewed and fenced for the block, released after; `EntryLockLost` once
    it is lost."""
    async with _renewed(lease):
        with fenced(lease):
            yield


@contextlib.asynccontextmanager
async def pass_lease(kind: str, org: str, namespace: str) -> AsyncIterator[None]:
    """Hold the entry's `<kind>:<org>/<namespace>` lease for the block, renewed and fencing
    the code store's writes: without waiting and without the host's file, `EntryLockHeld`
    at once when another process holds it."""
    name = f"{kind}:{_part(org)}/{_part(namespace)}"
    lease = await _take_lease(org, namespace, wait=False, name=name)
    async with _holding(lease):
        yield


class BuildSuperseded(Exception):
    """A native pass's claim, at its first apply or its first read of the marks, found its
    tier's watermark moved past the row the pass built from (`claim_tier_rows`): the row
    was written since the pass read it, as a batch writes it when it publishes while the
    pass builds, whatever its commit. The pass applies, marks and moves nothing, and its
    next one builds from the watermark it then finds."""


class BatchPending(BuildSuperseded):
    """A native pass's claim found that an uploaded batch of its tier began its apply and
    is still pending (`applying_key`): its apply wrote rows of its commit, or some of
    them, and gave the rows lease up before it was recorded applied
    (`scip_apply._apply_held`): its move found the file-rows fence held, its lease was
    lost, or it failed while the key still names it (`_named`), so a move from the
    watermark the pass read would vouch for them; or its move landed and its applied
    record failed (`_moved`), so it applies and moves again. The pass applies, marks and
    moves nothing, and its next one builds from the watermark the batch moves, or in full
    when the claim cleared it for a batch whose parts or record expired
    (`_no_batch_unmoved`). Or the pass's move found that an upload had replaced a part of
    the batch whose record it took, since the claim: the move is taken back, the batch is
    pending again, and the next claim or batch marks the files of both (`pass_move`)."""


class BatchExpired(BatchPending):
    """The batch the claim found pending, its apply begun, had its parts expire before its
    move, or its record: no pass applies it again, so the claim marked the files it may
    have written stale (`mark_unmoved_rows`), cleared the tier's watermark and the key
    (`_no_batch_unmoved`), and the next pass indexes in full."""


class NamedBatch(NamedTuple):
    """The batch a tier's `applying_key` names (`named_batch`): its ID, "" for none, the
    commit it applies, `owed`, whether its move is still owed ("pending" while it is
    pending with every part in, "expired" once a part or its record expired before its
    move, or once it was recorded failed before its move with the key still naming it, as
    a batch whose parts no apply takes is, or one a build before this one recorded, or a
    job under the Postgres authority whose runs reached their cap, or for a native pass's
    apply until its move landed; "" when it was recorded applied, or that move landed),
    `since`, the version the rows of every attempt of it are read from: the earlier of
    the key row's and its upload's (`named_detail`), less the clock margin
    (`named_since`), and `digest`, the digest of the parts its apply read
    (`scip_jobs.parts_digest`), "" for a key that names none, a native pass's apply, or
    a key a build before this one wrote. `over` is the attempt whose record in the
    watermark the move of this apply takes (`named_detail`), None for none, and for a
    batch recorded applied, whose move accounted for it."""

    batch_id: str
    commit: str
    owed: Literal["pending", "expired", ""]
    since: int = 0
    digest: str = ""
    over: MovedAttempt | None = None


class _RowsClaim:
    """A pass's claim on its tier's compiler rows of one entry: the rows lease it takes at
    its first apply, or its first read of the marks when it applies nothing (a Go full
    run, before its read of the files with compiler rows) (`claim_tier_rows`), None until
    then, held renewed by `held` to the end of its run, and
    the version of the watermark's row the pass built from (`built_from`), None until it
    read it, the watermark's commit it built from (`base`), and what the pass named its
    apply under the tier's `applying_key` (`name_pass_apply`), "" until it named it and
    once its move gave it up, and the uploaded batch's attempt whose record in the
    watermark the pass's write of it takes (`over`, `mark_reopened_rows`)."""

    def __init__(self, key: tuple[str, str, str]) -> None:
        self.key = key
        self.lease: leases.Lease | None = None
        self.held = contextlib.AsyncExitStack()
        self.version: int | None = None
        self.base: str | None = None
        self.named = ""
        self.over: MovedAttempt | None = None


# The claim the native pass the current task runs takes at its first apply, or its first
# read of the marks or, in a Go full run, of the files with compiler rows (`tier_rows`).
_claim: contextvars.ContextVar[_RowsClaim | None] = contextvars.ContextVar(
    "loom_tier_rows_claim", default=None
)


@contextlib.asynccontextmanager
async def tier_rows(watermark: str, org: str, namespace: str) -> AsyncIterator[None]:
    """Run a native pass of the tier whose watermark is `watermark` on the entry
    (`run_tier`): its first apply, or its first read of the marks when it applies nothing
    (a Go full run's read of the files with compiler rows, after its build), claims the
    tier's compiler rows of the entry, taking their lease (`rows_lease_name`)
    once no uploaded batch of the tier, of any process, holds it (`claim_tier_rows`), and
    the claim holds, renewed, until the block ends, after the pass's move. So no batch
    applies or moves between the pass's apply and its move, and the pass applies nothing
    between a batch's apply and its move (`batch_held`), a move that waits past the
    batch's hold included (`BatchPending`). While the pass builds, before its claim, it
    holds nothing and batches apply. The block's code-store writes check the claim's lease
    before each attempt, beside the entry lease the pass holds, if any (`check_held`);
    once it is lost the block is cancelled and `EntryLockLost` raised."""
    claim = _RowsClaim((watermark, org, namespace))
    token = _claim.set(claim)
    # a pass that holds no entry lease (ClickHouse-only) is fenced by its claim alone
    fence = write_fence.set(check_held) if write_fence.get() is None else None
    try:
        async with claim.held:
            yield
    finally:
        if fence is not None:
            write_fence.reset(fence)
        _claim.reset(token)


def built_from(
    watermark: str, org: str, namespace: str, version: int, *, base: str | None = None
) -> None:
    """Record `version`, the version of the entry's `watermark` row that the native pass the
    current task runs read before it built (`compiler_tier.read_watermark`), or wrote
    since, as the row its claim must find (`claim_tier_rows`), and with `base` the commit
    it holds, the base of the pass's window. Nothing outside a pass of that watermark on
    the entry (`tier_rows`)."""
    claim = _claim.get()
    if claim is not None and claim.key == (watermark, org, namespace):
        claim.version = version
        if base is not None:
            claim.base = base


def built_version(org: str, namespace: str) -> int | None:
    """The version `built_from` recorded for the native pass the current task runs on the
    entry, which a write of its watermark lands one past (`set_state`'s `past`); None
    outside such a pass or before it read the row."""
    claim = _claim.get()
    return claim.version if claim is not None and claim.key[1:] == (org, namespace) else None


async def claim_tier_rows(repo: CodeRepo, org: str, namespace: str) -> None:
    """Take the claim of the native pass the current task runs on the entry, at its first
    apply, or before its first read of the marks when it applies nothing (a Go full run,
    before its read of the files with compiler rows): the tier's rows
    lease, waited for while a batch of the tier holds it or the lease store does not answer
    (`_wait_for_rows`), and held to the end of the run (`tier_rows`). Then read
    the watermark's row again: one past the row the pass built from (`built_from`) was
    written by a batch that published while the pass built, whose rows and marks the
    pass's older ones would replace while the batch's watermark stays, so the pass
    applies, marks and moves nothing (`BuildSuperseded`), nor while a batch of the tier
    whose apply began is still pending, whose rows may stand unmoved (`BatchPending`): no
    batch applies once the claim holds the lease. A batch uploaded and not yet applied,
    as where the apply worker is off, holds nothing. `EntryLockUnavailable` when the lease
    store has not answered for a lease's TTL. Nothing outside a pass (`tier_rows`), for
    another entry, or once taken."""
    claim = _claim.get()
    if claim is None or claim.lease is not None or claim.key[1:] != (org, namespace):
        return
    lease = await _wait_for_rows(claim)
    await claim.held.enter_async_context(_renewed(lease))
    claim.lease = lease
    await _unmoved(repo, claim)
    await _no_batch_unmoved(repo, claim)


async def _no_batch_unmoved(repo: CodeRepo, claim: _RowsClaim) -> None:
    """`BatchPending` when the batch the tier's `applying_key` names is still pending with
    every part in, as the apply worker takes a batch (`named_batch`). One whose parts or
    record expired is applied by no pass again, and its rows, which no move vouched for
    and no mark keeps stale, could stand under any later watermark: the claim marks the
    files it may have written stale, or ended a mark of (`mark_unmoved_rows`), which a
    later batch's move leaves in force, then clears the watermark, one version past the
    row the pass built from (`built_from`), and the key, so the next pass indexes in
    full, and gives the build up (`BatchExpired`). A native pass's apply that its move did
    not follow (`name_pass_apply`) is marked the same way, and the key given up, but the
    pass goes on: its own apply ends the marks of the files its window applies, and the
    rest read stale until a delta of the tier applies them. A key that names a batch
    recorded applied, or a native pass's apply whose move landed, is given up alone. The
    files of a batch that moved the watermark, its parts replaced since, are marked too
    (`mark_reopened_rows`), and the pass goes on."""
    from server.code.domain.index.compiler_tiers import PASS_APPLY, applying_key

    watermark, org, namespace = claim.key
    named = await named_batch(repo, org, namespace, watermark)
    if named.owed == "pending":
        raise BatchPending(
            f"{watermark} waits for the move of batch {named.batch_id}, whose apply began"
        )
    check_held()
    claim.over = await mark_reopened_rows(repo, org, namespace, watermark, named)
    if named.batch_id and not named.owed:
        # recorded applied, or a native pass's whose move landed, its key not given up
        # (`scip_apply._give_key_up`, `give_pass_apply_up`): given up here, or its record's
        # expiry, or a later write of the watermark, would read it expired
        check_held()
        await repo.set_state(org, namespace, applying_key(watermark), "")
    if named.owed != "expired":
        return
    check_held()
    await mark_unmoved_rows(repo, org, namespace, watermark, named)
    if named.batch_id.startswith(PASS_APPLY):
        await repo.set_state(org, namespace, applying_key(watermark), "")
        return
    detail = "an uploaded batch's apply began and its parts or record expired before its move"
    await clear_watermark(repo, org, namespace, watermark, detail=detail, past=claim.version)
    await repo.set_state(org, namespace, applying_key(watermark), "")
    raise BatchExpired(
        f"{watermark} cleared for a full run: batch {named.batch_id} began its apply and its"
        " parts or record expired before its move"
    )


async def name_pass_apply(
    repo: CodeRepo, org: str, namespace: str, commit: str, *, moving: bool = False
) -> None:
    """Name the apply of the native pass the current task runs under its tier's
    `applying_key`, after its claim (`claim_tier_rows`) and before its first row, as a batch
    names itself (`scip_apply._apply_held`): `PASS_APPLY` and `commit`, the commit's detail
    beside it (`named_detail`). A pass whose move does not follow, as one that finds the
    file-rows fence held (`FileRowsHeld`), fails, or stops, leaves the key, which the tier's
    next claim, or a batch, reads as a batch that expired before its move (`named_batch`):
    the apply's rows and the marks it ended stand under no move that vouched for them, and a
    later window from the watermark it left may not hold their files, so that claim marks
    them (`_no_batch_unmoved`). Its move names the apply beside its commit in the
    watermark's row (`pass_move_detail`) and then gives the key up (`give_pass_apply_up`),
    so a pass that stops between the two leaves a key that owes nothing. Nothing outside a
    pass, for another entry, once named, or for an apply of the commit the watermark the
    pass built from holds (`built_from`), whose rows that watermark vouches for, as a Go
    pass's retire of the deletions it owes at its target writes them. That one is named too
    when its pass is `moving`, as its move takes the record of a batch's attempt
    (`pass_move`), which the key then keeps."""
    from server.code.domain.index.compiler_tiers import PASS_APPLY, applying_key, named_detail

    claim = _claim.get()
    if claim is None or claim.named or claim.key[1:] != (org, namespace):
        return
    if commit == claim.base and not moving:
        return
    check_held()
    detail = named_detail(commit, None, over=claim.over)
    await repo.set_state(
        org, namespace, applying_key(claim.key[0]), PASS_APPLY + commit, detail=detail
    )
    claim.named = PASS_APPLY + commit


def pass_move_detail(org: str, namespace: str) -> str:
    """The detail the move of the native pass the current task runs writes beside its
    commit in its tier's watermark (`scip_delta.move_watermark`, and the Go worker's
    `_move_watermark`): the apply its claim named under the tier's `applying_key`
    (`name_pass_apply`), as a batch's move names its attempt (`moved_detail`). A claim, or
    the stale read, that finds the key still naming that apply reads its move as landed
    (`named_batch`, `CodeRepo._unmoved_applies`): a pass stopped after the move and before
    its give-up (`give_pass_apply_up`) leaves nothing unvouched. It names no batch, so a
    reader that tells a Go batch's watermark from a native one reads it as native
    (`compiler_tiers.pass_moved`). "" outside a pass, for another entry, or when it named
    none."""
    from server.code.domain.index.compiler_tiers import moved_detail

    claim = _claim.get()
    if claim is None or not claim.named or claim.key[1:] != (org, namespace):
        return ""
    return moved_detail(claim.named, "")


async def claim_unmoved_apply(repo: CodeRepo, org: str, namespace: str, watermark: str) -> None:
    """For a native pass that finds its tier current at the watermark's commit, so builds
    and moves nothing: claim the tier's rows (`claim_tier_rows`) when its `applying_key`
    names an apply whose move is owed and that no pass applies again (`named_batch`'s
    "expired"): a native pass's apply that its move did not follow (`name_pass_apply`), or
    an uploaded batch whose parts or record expired, or that was recorded failed, before
    its move, as one that lost its lease after its rows leaves it. The branch may have gone
    back to the watermark's commit since that apply, which a later window would not hold,
    and no later pass of a current tier claims: the claim marks the files the apply may
    have written, and for a batch clears the watermark and the key (`BatchExpired`). A
    native pass's apply whose move landed, its key not given up, is claimed too, which
    gives the key up and marks nothing (`_no_batch_unmoved`). A batch pending with every
    part in is left to its own apply and move. Nothing otherwise."""
    from server.code.domain.index.compiler_tiers import PASS_APPLY

    named = await named_batch(repo, org, namespace, watermark)
    if named.owed == "expired" or named.batch_id.startswith(PASS_APPLY):
        await claim_tier_rows(repo, org, namespace)


async def give_pass_apply_up(repo: CodeRepo, org: str, namespace: str) -> None:
    """Empty the tier's `applying_key` the native pass the current task runs named its
    apply under (`name_pass_apply`), once its watermark's move has landed. A write that
    fails fails the pass. The next claim reads the key as an apply whose move landed where
    that move named it in the watermark's row (`pass_move_detail`), and gives it up, and
    as an apply its move did not follow where the row names none. Nothing outside a pass,
    for another entry, or when it named none."""
    from server.code.domain.index.compiler_tiers import applying_key

    claim = _claim.get()
    if claim is None or not claim.named or claim.key[1:] != (org, namespace):
        return
    check_held()
    await repo.set_state(org, namespace, applying_key(claim.key[0]), "")
    claim.named = ""


async def named_batch(repo: CodeRepo, org: str, namespace: str, watermark: str) -> NamedBatch:
    """The batch the `applying_key` of the tier `watermark` names, with the commit the key
    holds beside it, and whether its move is owed (`NamedBatch`): pending with every part
    in, as the apply worker takes a batch (`pending_scip_batches`), its parts counted in
    the bucket for a job placed there (`pg_scip_jobs.parts_kept`), or expired, pending
    with a part gone, recorded failed, or with no record left (`_batch_status`), the ID
    kept: no pass applies it again. A record whose producer applies for another tier is an
    upload sent under the ID since, which ingest refuses and a pod of the release before
    takes, and which replaced the parts of the attempt the key names: expired too, whatever
    its status. Once the tier's watermark records the move of the
    attempt the key names (`moved_by`), that batch owes nothing, nor does one recorded
    failed since, as an upload that stopped after it replaced some of its parts is. A native
    pass's apply (`name_pass_apply`) owes nothing once the watermark's row records its
    move at the commit the key holds (`pass_move_detail`), and reads expired otherwise:
    its move did not follow."""
    from server.code.domain.index.compiler_tiers import (
        PASS_APPLY,
        applying_key,
        moved_by,
        named_detail_of,
        named_over_of,
        named_since,
        watermark_key_for,
    )
    from server.code.store.index import pg_scip_jobs
    from server.core.ch import own_write_reads

    with own_write_reads():
        entry = await repo.get_state_entry(org, namespace, applying_key(watermark)) or {}
        batch_id = str(entry.get("value") or "")
        commit, uploaded, digest = named_detail_of(entry.get("detail"))
        over = named_over_of(entry.get("detail"))
        # every attempt's rows follow the upload, one that named itself again after a
        # later batch replaced the key included
        version = int(entry.get("version") or 0)
        since = named_since(min(version, uploaded) if uploaded else version)
        if not batch_id:
            return NamedBatch("", "", "")
        if batch_id.startswith(PASS_APPLY):  # a native pass's apply, moved or not
            moved = await repo.get_state_entry(org, namespace, watermark)
            landed = moved_by(moved, commit, batch_id, digest)
            return NamedBatch(batch_id, commit, "" if landed else "expired", since, digest, over)
        status, total, payload, producer = await _batch_status(repo, org, namespace, batch_id)
        if not status:
            return NamedBatch(batch_id, commit, "expired", since, digest, over)
        if status == "failed" or watermark_key_for(producer) != watermark:
            moved = await repo.get_state_entry(org, namespace, watermark)
            landed = moved_by(moved, commit, batch_id, digest)
            return NamedBatch(batch_id, commit, "" if landed else "expired", since, digest, over)
        if status != "pending":  # recorded applied once its move accounted for `over`
            return NamedBatch(batch_id, commit, "", since, digest)
        if payload is not None and payload.get("parts_in") == "bucket":
            received = await pg_scip_jobs.parts_kept(org, namespace, batch_id, payload)
        else:
            received = await repo.scip_parts_received(org, namespace, batch_id, total)
    complete = received and received >= total
    owed: Literal["pending", "expired"] = "pending" if complete else "expired"
    return NamedBatch(batch_id, commit, owed, since, digest, over)


async def _batch_status(
    repo: CodeRepo, org: str, namespace: str, batch_id: str
) -> tuple[str, int, dict[str, Any] | None, str]:
    """The batch's status as `code.scip_status` names it, its part count, the payload of
    its job, which says where its parts are, and its producer: read from its record under
    the ClickHouse authority, with no payload, and from its job under Postgres's
    (`pg_scip_jobs`); "" for none, or for a job an erasure cancelled."""
    from server.code.domain.index.scip_jobs import BATCH_STATUS
    from server.code.store.index import pg_scip_jobs
    from server.core import pg

    if pg.enabled():
        job = await pg_scip_jobs.status(org, namespace, batch_id)
        if job is None:
            return "", 0, None, ""
        fields = job.payload
        total, producer = int(fields.get("total_parts") or 0), str(fields.get("producer") or "")
        return BATCH_STATUS[job.state], total, fields, producer
    batch = await repo.get_scip_batch(org, namespace, batch_id)
    if batch is None:
        return "", 0, None, ""
    total, producer = int(batch.get("total_parts") or 0), str(batch.get("producer") or "")
    return str(batch.get("status")), total, None, producer


async def mark_unmoved_rows(
    repo: CodeRepo,
    org: str,
    namespace: str,
    watermark: str,
    named: NamedBatch,
    *,
    but: Collection[str] = (),
) -> None:
    """Mark stale, at the commit of `named`, a batch the tier's `applying_key` names whose
    move is owed (`named_batch`), each file of the tier `watermark` moves with a compiler
    row version written since the batch's `since` (`scip_paths_written_since`), a
    tombstone included, and each whose mark of the tier was ended since
    (`scip_marks_written_since`), as an apply that finds a file's rows unchanged ends its
    mark and writes one of them again, none for a file whose newest row holds its commit
    already or, by a late delta, one a later build wrote (`scip_delta._apply_file`,
    `_agreeing`), so every file an apply listed, written
    or not, `MARKS_PAGE` at a time: the files the batch may have written,
    whose list an expired one's parts took with them, and a file another build wrote from
    the clock margin before the batch's upload (`named_since`), or before the apply of one
    that moved (`mark_reopened_rows`). Until then the stale read
    reads the files of the attempt the key names stale (`CodeRepo.scip_stale_paths`). A
    mark stands under any later move, until a delta of the tier applies or deletes the
    file. None of `but` is marked: the files a full run applied since."""
    from server.code.domain.index.compiler_tiers import TIERS
    from server.code.domain.index.state import MARKS_PAGE, SCIP_STALE_PREFIX
    from server.core.ch import own_write_reads

    tier = next(t.producer for t in TIERS if t.watermark_key == watermark)
    prefix = f"{SCIP_STALE_PREFIX}{tier}:"
    since = named.since
    value = named.commit or named.batch_id  # a mark holds a value; an empty one is none
    reads: tuple[Callable[[str], Awaitable[list[str]]], ...] = (
        lambda after: repo.scip_marks_written_since(
            org, namespace, tier, since, limit=MARKS_PAGE, after=after
        ),
        lambda after: repo.scip_paths_written_since(
            org, namespace, since, tier, limit=MARKS_PAGE, after=after
        ),
    )
    for read in reads:
        after = ""
        while True:
            with own_write_reads():
                page = await read(after)
            if marked := {prefix + p: value for p in page if p not in but}:
                await repo.set_states(org, namespace, marked)
            if len(page) < MARKS_PAGE:
                break
            after = page[-1]


async def mark_reopened_rows(
    repo: CodeRepo,
    org: str,
    namespace: str,
    watermark: str,
    named: NamedBatch,
    *,
    but: Collection[tuple[str, str]] = (),
) -> MovedAttempt | None:
    """Mark stale the files of the attempt whose record in the tier's watermark the next write
    of it takes, by the batch or the native pass that calls this, holding the tier's rows, as
    an unmoved one's (`mark_unmoved_rows`), where an upload replaced a part of its batch since
    (`replaced`): the new parts may leave out a file the attempt wrote. Such a batch is
    pending again, or failed where the upload stopped halfway, and applies once its other
    parts land. The attempt is the one whose move the watermark records, or its clear kept
    (`moved_attempt_of`), none where that is the move of the apply `named`, read under those
    rows (`named_batch`), and is still owed, as the caller marks the files of `named`. The one
    `named` keeps (`over`) is marked too: its run may have stopped before it looked at that
    one's parts, or put its move back. Nothing where the attempt is one of `but`, a batch
    ID and a digest each: the caller's own, or one it marked. Answers the first whose parts
    are still those it applied: the caller's move looks at them again once it lands
    (`pass_move`, `scip_apply._publish`), and a clear keeps it (`clear_watermark`)."""
    from server.code.domain.index.compiler_tiers import moved_attempt_of
    from server.core.ch import own_write_reads

    with own_write_reads():
        moved = moved_attempt_of(await repo.get_state_entry(org, namespace, watermark))
    if moved is not None and named.owed and moved[:2] == (named.batch_id, named.digest):
        moved = None
    kept: MovedAttempt | None = None
    for attempt in dict.fromkeys((moved, named.over)):
        if attempt is None or attempt[:2] in but:
            continue
        if await replaced(repo, org, namespace, watermark, attempt):
            await _mark_attempt(repo, org, namespace, watermark, attempt)
        else:
            kept = kept or attempt
    return kept


async def _mark_attempt(
    repo: CodeRepo,
    org: str,
    namespace: str,
    watermark: str,
    moved: MovedAttempt,
    *,
    but: Collection[str] = (),
) -> None:
    """Mark stale the files of an attempt that moved the tier's watermark, as an unmoved one's
    (`mark_unmoved_rows`), none of `but`."""
    batch = NamedBatch(moved.batch_id, moved.commit, "pending", moved.since, moved.digest)
    await mark_unmoved_rows(repo, org, namespace, watermark, batch, but=but)


async def replaced(
    repo: CodeRepo, org: str, namespace: str, watermark: str, moved: MovedAttempt
) -> bool:
    """Whether an upload replaced a part of the batch of `moved` since that attempt applied it
    (`_stored_hashes`). The ClickHouse authority stores the part before the batch's record
    reads pending again, so the parts of a batch recorded applied count too where the upload
    makes it so: a stored copy of a part holds other bytes (`scip_part_replaced`). Parts sent
    again once those applied expired replace none, and that batch stays applied, as does one
    that lost a part. Nor is one replaced that holds the parts that moved, as one a run or an
    operator left to apply again does, one with no record left, or an upload of another tier
    sent under the ID."""
    from server.code.domain.index.compiler_tiers import watermark_key_for
    from server.code.domain.index.scip_jobs import parts_digest
    from server.core import pg
    from server.core.ch import own_write_reads

    with own_write_reads():
        status, total, _, producer = await _batch_status(repo, org, namespace, moved.batch_id)
        if not status or watermark_key_for(producer) != watermark:
            return False
        if status not in ("pending", "failed") and (
            pg.enabled()  # the job records the part and its own state in one statement
            or not await repo.scip_part_replaced(org, namespace, moved.batch_id, total)
        ):
            return False
        stored = await _stored_hashes(repo, org, namespace, moved.batch_id, total)
    if status not in ("pending", "failed") and len(stored) < total:
        return False
    return bool(stored) and parts_digest(stored) != moved.digest


class WatermarkMove:
    """A move of a tier's `watermark` that may not stand, written by `to` and put back by
    `taken_back_unless_it_stands`. It stands once `stands` is set."""

    def __init__(self, repo: CodeRepo, org: str, namespace: str, watermark: str) -> None:
        self._repo, self._key = repo, (org, namespace, watermark)
        self._before: StateEntry | None = None
        self._begun = self.stands = False

    async def to(
        self, commit: str, detail: str, holds_to: datetime, *, past: int | None = None
    ) -> None:
        """Write the watermark's row at `commit`, its detail `detail`, holding to `holds_to`,
        one version past `past` where given, and keep the one it replaces."""
        from server.core.ch import own_write_reads

        with own_write_reads():
            self._before = await self._repo.get_state_entry(*self._key)
        self._begun = True  # from here its write may land, whatever it answers
        await self._repo.set_state(
            *self._key, commit, detail=detail, updated_at=holds_to, past=past
        )

    @contextlib.asynccontextmanager
    async def taken_back_unless_it_stands(self) -> AsyncIterator[None]:
        """Run the block, then put the watermark's row back where the block wrote it and the
        move does not stand, an error the block raised included, but for a cancelled run,
        which writes nothing more."""
        try:
            yield
        except Exception:
            await self._take_back()
            raise
        await self._take_back()

    async def _take_back(self) -> None:
        """Put the row back as it was before the move, or unset for none. Only the watermark of
        the writer's tier is written, under its rows lease, and past the move's row, so a
        native pass that read either builds nothing from it (`BuildSuperseded`)."""
        if self.stands or not self._begun:
            return
        put = functools.partial(self._repo.set_state, *self._key)
        if (row := self._before) is None:
            await put("")
        else:
            await put(row["value"], detail=row["detail"], updated_at=row["updated_at"])


async def pass_move(
    repo: CodeRepo,
    org: str,
    namespace: str,
    watermark: str,
    commit: str,
    *,
    stamp: datetime,
    past: int | None,
    applied: Collection[str] | None = None,
) -> None:
    """Write the move of the native pass the current task runs: the tier's watermark at
    `commit`, stamped `stamp`, one version past `past`, naming its apply beside the commit
    (`pass_move_detail`), then give up the key that apply is named under
    (`give_pass_apply_up`). A move that takes the record of a batch's attempt (the claim's
    `over`) looks at that batch's parts once it landed (`replaced`): where an upload
    replaced one since the claim, the row is put back, the key kept, and the pass is given
    up (`BatchPending`), so the next claim or batch marks the files of both applies, as it
    does where the run stops between the two. The move of a full run, which names the files it
    `applied`, stands, as the next would build them all again: the attempt's other files are
    marked. Where that run stops between the two, its own read stale too, until a delta
    applies them."""
    claim = _claim.get()
    over = claim.over if claim is not None and claim.key == (watermark, org, namespace) else None
    if over is not None:
        # one that applied nothing, or at the watermark's own commit, too
        await name_pass_apply(repo, org, namespace, commit, moving=True)
    check_held()
    move = WatermarkMove(repo, org, namespace, watermark)
    move.stands = over is None or applied is not None
    async with move.taken_back_unless_it_stands():
        await move.to(commit, pass_move_detail(org, namespace), stamp, past=past)
        if over is not None and not await replaced(repo, org, namespace, watermark, over):
            move.stands = True
        elif over is not None and applied is not None:
            await _mark_attempt(repo, org, namespace, watermark, over, but=applied)
    if over is not None and not move.stands:
        raise BatchPending(
            f"{watermark} waits for batch {over.batch_id}: an upload replaced its parts while"
            " the pass applied"
        )
    await give_pass_apply_up(repo, org, namespace)


async def clear_watermark(
    repo: CodeRepo,
    org: str,
    namespace: str,
    watermark: str,
    *,
    detail: str,
    past: int | None,
    updated_at: datetime | None = None,
) -> int:
    """Clear the tier's watermark for a full run, one version past `past`, `detail` its
    reason, and answer the row's version. The row keeps the attempt whose record the clear
    takes, where the claim, or `check_unmoved`, found its parts as it applied them
    (`cleared_detail`). Every file of the tier reads stale under it, and the next to write the
    tier's rows, a batch or a pass, looks at those parts first (`mark_reopened_rows`), so one
    an upload replaced since, before the clear or after it, leaves no file unmarked."""
    from server.code.domain.index.compiler_tiers import cleared_detail

    claim = _claim.get()
    over = claim.over if claim is not None and claim.key == (watermark, org, namespace) else None
    return await repo.set_state(
        org,
        namespace,
        watermark,
        "",
        detail=cleared_detail(detail, over),
        updated_at=updated_at,
        past=past,
    )


async def stored_digest(repo: CodeRepo, org: str, namespace: str, batch_id: str, total: int) -> str:
    """The `parts_digest` of the batch's `total` parts as they are stored now
    (`_stored_hashes`); "" for none."""
    from server.code.domain.index.scip_jobs import parts_digest

    stored = await _stored_hashes(repo, org, namespace, batch_id, total)
    return parts_digest(stored) if stored else ""


async def _stored_hashes(
    repo: CodeRepo, org: str, namespace: str, batch_id: str, total: int
) -> list[str]:
    """The hash of each of the batch's `total` parts stored now, or under the Postgres
    authority as its job recorded them, in the parts' order. No payload is read."""
    from server.code.domain.index.blame_range import sha_text
    from server.code.store.index import pg_scip_jobs
    from server.core import pg
    from server.core.ch import own_write_reads

    if pg.enabled():
        hashes = await pg_scip_jobs.recorded_hashes(org, namespace, batch_id, total)
    else:
        with own_write_reads():
            rows = await repo.scip_part_hashes([(org, namespace, batch_id)])
        hashes = {int(r["seq"]): sha_text(r["payload_hash"]) for r in rows}
    return [hashes[seq] for seq in sorted(hashes) if seq < total]


async def check_unmoved(repo: CodeRepo, org: str, namespace: str) -> None:
    """Read the watermark's row again as the claim does (`claim_tier_rows`), after a batch
    of the tier that holds the entry's rows is done, holding their lease, waited for as the
    claim waits (`_wait_for_rows`), for the read and the marks alone, without taking the
    claim: for a pass that resets its watermark before it builds (the Go tier's module
    failure, the JVM tier's note whose inputs changed), which lets batches apply while it
    builds. The reset takes the record of a batch's move, so the files of one whose parts an
    upload replaced since are marked first (`mark_reopened_rows`), and the reset keeps one
    whose parts are still those it applied (`clear_watermark`).
    `BuildSuperseded` when a batch moved it since the pass read it. The reset lands one
    version past that row (`built_version`), so a batch that publishes after this read
    keeps its row too, and the claim finds it. Nothing outside a pass (`tier_rows`), for
    another entry, or once the claim is taken."""
    claim = _claim.get()
    if claim is None or claim.lease is not None or claim.key[1:] != (org, namespace):
        return
    async with _renewed(await _wait_for_rows(claim)):
        await _unmoved(repo, claim)
        named = await named_batch(repo, org, namespace, claim.key[0])
        claim.over = await mark_reopened_rows(repo, org, namespace, claim.key[0], named)


async def _wait_for_rows(claim: _RowsClaim) -> leases.Lease:
    """The claim's rows lease, taken once no batch holds it (`batch_held`). A lease store
    that does not answer is a transient failure: the take is retried in the same way, and
    `EntryLockUnavailable` raised only once the store has not answered for as long as a
    lease lives (`entry_lease_ttl_s`), as an entry lease's take fails. While it waits the
    pass stops when its supervisor stops it (`pass_context.check_stop`), and its deadline
    cuts it."""
    from server.workers import pass_context

    unanswered: float | None = None  # when the store first did not answer, in a row
    while True:
        try:
            return await _take_rows(claim.key)
        except EntryLockHeld:
            unanswered = None
        except EntryLockUnavailable as e:
            if unanswered is None:
                unanswered = time.monotonic()
                logger.warning("%s; the claim retries", e)
            elif time.monotonic() - unanswered >= entry_lease_ttl_s():
                raise
        pass_context.check_stop()
        await asyncio.sleep(_POLL_S)


async def _take_rows(key: tuple[str, str, str]) -> leases.Lease:
    """The rows lease of `key` (watermark, org, namespace), taken without waiting, for a
    holder of its own, so a second take in this process is refused as another process's
    is: `EntryLockHeld` while any other holder keeps it, `EntryLockUnavailable` when the
    lease store does not answer."""
    return await _take_lease(key[1], key[2], wait=False, name=rows_lease_name(*key), kind="rows")


async def _unmoved(repo: CodeRepo, claim: _RowsClaim) -> None:
    """`BuildSuperseded` when the watermark's row is past the one the pass built from."""
    from server.core.ch import own_write_reads

    if claim.version is None:
        return
    org, namespace = claim.key[1:]
    with own_write_reads():
        entry = await repo.get_state_entry(org, namespace, claim.key[0])
    if (version := int((entry or {}).get("version") or 0)) > claim.version:
        raise BuildSuperseded(
            f"{claim.key[0]} moved while the pass built (row version {version}, built from"
            f" {claim.version}); the next pass builds from it"
        )


@contextlib.asynccontextmanager
async def batch_held(tier: str, org: str, namespace: str) -> AsyncIterator[None]:
    """Hold the entry's compiler rows of `tier` for an uploaded batch, from its apply
    through its watermark's move (`scip_apply`): their lease (`rows_lease_name`), taken
    without waiting, renewed and fencing the block's writes, so no native pass of the
    tier, of any process, applies in between and leaves its older rows under the batch's
    watermark (`tier_rows`). `EntryLockHeld` at once while a native pass holds them,
    `EntryLockUnavailable` when the lease store does not answer, and `EntryLockLost` once
    the lease is lost, the block cancelled."""
    from server.code.domain.index.compiler_tiers import watermark_key_for

    lease = await _take_rows((watermark_key_for(tier), org, namespace))
    async with _holding(lease):
        yield


@contextlib.asynccontextmanager
async def entry_lock(org: str, namespace: str, *, wait: bool) -> AsyncIterator[Path]:
    """Hold the entry's lock for the block.

    `wait=False` raises `EntryLockHeld` at once when another pass holds it;
    `wait=True` waits until it is free.
    """
    path = entry_lock_path(org, namespace)
    fd = await _acquire(path, wait=wait)
    if fd is None:
        raise EntryLockHeld(org, namespace, path)
    try:
        lease = await _take_lease(org, namespace, wait=wait)
        async with _holding(lease):
            yield path
    finally:
        os.close(fd)  # closing the only fd releases the flock
