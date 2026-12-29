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

The memory link worker's queue lease, `code_links/queue`, takes this TTL and this fence for
its cursors (`server.memory.app.code_links.queue_lease`); an erasure waits for it, so the
TTL also bounds how long a killed worker holds an erasure up.

`python -m server.cli code scip-lock-path --org ORG --namespace NS` prints the
file's path.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import os
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path
from urllib.parse import quote

from server.code.app.index.repo_modes import open_lock_file, prepare_lock_file
from server.code.store.index.base import write_fence
from server.core import leases
from server.core.file_lock import lock_exclusive
from server.core.listed_names import quoted_name
from server.settings import settings

# The shortest TTL of an entry lease (`entry_lease_ttl_s`).
_MIN_LEASE_TTL_S = 180.0  # not a setting: the lease takeover protocol between replicas
# The environment variable the `entry-lock` wrapper hands its command the holder in.
HOLDER_ENV = "LOOM_ENTRY_LEASE_HOLDER"
# How often a waiting pass retries the host's lock file.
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
    """Another pass holds this entry's lock (non-blocking mode only). `holder`: who held its
    lease when the last attempt read it ('' when unknown, or for the host's file)."""

    def __init__(self, org: str, namespace: str, path: Path | str, *, holder: str = "") -> None:
        super().__init__(f"{org}/{namespace}: entry lock held ({path})")
        self.org = org
        self.namespace = namespace
        self.path = path
        self.holder = holder


class EntryLockUnavailable(Exception):
    """The deployment-wide lock could not be taken (ClickHouse or Keeper
    unreachable, a refused statement): not known to be held, so the pass is an
    error, not a skip, and does not run."""


class EntryLockLost(Exception):
    """The lease a pass writes under, an entry's or the memory link worker's, was lost while
    the pass held it: another host may do its work now, so this pass writes nothing
    further."""

    def __init__(self, name: str) -> None:
        super().__init__(f"lease {name} lost")


def _held_by_blocks() -> tuple[leases.Lease, ...]:
    """Every lease of the enclosing fenced blocks, the innermost last."""
    innermost = _current.get()
    return (*_all.get(), *(() if innermost is None else (innermost,)))


def lease_lost() -> bool:
    """A lease of the enclosing fenced blocks was lost (False outside one): every lease the
    operation holds counts, not only the innermost."""
    return any(not lease.held for lease in _held_by_blocks())


def holds(name: str) -> bool:
    """Whether a lease of the enclosing fenced blocks is `name` and still held (False outside
    one): what an operation that must run under a lease the caller took checks."""
    return any(lease.name == name and lease.held for lease in _held_by_blocks())


def current_holder() -> str:
    """The holder of the enclosing fenced block's lease ('' outside one)."""
    lease = _current.get()
    return lease.holder if lease is not None else ""


def check_held() -> None:
    """Raise `EntryLockLost` when a lease of the enclosing fenced blocks (`entry_lock`,
    `pass_lease`, `fenced`, a grant) was lost. No store call; outside a block, nothing."""
    for lease in _held_by_blocks():
        if not lease.held:
            raise EntryLockLost(lease.name)


def _part(name: str) -> str:
    return quote(name, safe="").replace(".", "%2E")


def entry_lock_path(org: str, namespace: str) -> Path:
    """The lock file for one configured entry (relative settings resolve
    against the working directory, as the checkout paths do)."""
    return Path(settings.code_scip_lock_dir) / f"scip.{_part(org)}.{_part(namespace)}.lock"


def entry_lease_name(org: str, namespace: str) -> str:
    return f"scip_entry:{_part(org)}/{_part(namespace)}"


def copy_lease_name(org: str, namespace: str) -> str:
    """The claim on an index while it is copied into its repository's store."""
    return f"code_store_copy:{_part(org)}/{_part(namespace)}"


async def take_claim(org: str, namespace: str, name: str, *, wait_s: float = 0.0) -> leases.Lease:
    """The lease `name`, waiting `wait_s` for its holder and without renewal (`EntryLockHeld`
    while another holds it, `EntryLockUnavailable` when it could not be asked): what
    `grants.granted` takes."""
    return await _take_lease(org, namespace, wait=False, name=name, wait_s=wait_s)


def refresh_busy(namespace: str, holder: str = "") -> Exception:
    """The refusal of an operation that found the entry's refresh lease held past its wait,
    naming the holder its last attempt read (`holder`, '' when it read none)."""
    from server.core.errors import ValidationError

    by = f" ({holder} holds it)" if holder else ""
    return ValidationError(
        f"{quoted_name(namespace)} is being indexed or changed by another operation{by}; "
        "retry shortly",
        code="BUSY",
        holder=holder,
    )


def copy_busy(namespace: str, holder: str = "") -> Exception:
    """The refusal of an operation that found the index's claim held, naming its holder."""
    from server.core.errors import ValidationError

    by = f" ({holder} holds it)" if holder else ""
    return ValidationError(
        f"{quoted_name(namespace)} is being copied into its repository's store{by}; retry shortly",
        code="BUSY",
        holder=holder,
    )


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


# The lease of the innermost fenced block the current task is in (`fenced`), and every lease
# of the enclosing ones.
_current: contextvars.ContextVar[leases.Lease | None] = contextvars.ContextVar(
    "loom_entry_lease", default=None
)
_all: contextvars.ContextVar[tuple[leases.Lease, ...]] = contextvars.ContextVar(
    "loom_entry_leases", default=()
)


async def _take_lease(
    org: str, namespace: str, *, wait: bool, name: str = "", wait_s: float = 0.0
) -> leases.Lease:
    """The entry's deployment-wide lease (`name`, by default its `scip_entry:` lease).
    `EntryLockHeld` when another process holds it, `EntryLockUnavailable` when it could
    not be taken."""
    name = name or entry_lease_name(org, namespace)
    try:
        lease = await leases.take(
            name,
            ttl_s=entry_lease_ttl_s(),
            wait_s=settings.code_entry_lock_wait_s if wait else wait_s,
            poll_s=2.0,
            poll_max_s=30.0,
            raise_busy=True,
        )
    except leases.LeaseBusy as e:
        raise EntryLockHeld(org, namespace, name, holder=e.holder or "") from None
    except leases.LeaseUnavailable as e:
        raise EntryLockUnavailable(f"entry lease {name}: {e.__cause__ or e}") from e
    if lease is None:  # never with raise_busy; narrows the type
        raise EntryLockHeld(org, namespace, name)
    return lease


@contextlib.contextmanager
def fenced(*held: leases.Lease | None) -> Iterator[None]:
    """Run the block with `check_held()` checking `held` and every lease of the enclosing
    fenced blocks, before every write of the code store included; None fences nothing."""
    mine = tuple(lease for lease in held if lease is not None)
    if not mine:
        yield
        return
    token = _current.set(mine[-1])
    every = _all.set((*_all.get(), *mine))
    fence = write_fence.set(check_held)
    try:
        yield
    finally:
        with contextlib.suppress(ValueError):  # reset from another context
            write_fence.reset(fence)
        with contextlib.suppress(ValueError):
            _all.reset(every)
        with contextlib.suppress(ValueError):
            _current.reset(token)


# The entry leases the running pass holds, by (org, namespace), in each of its maps (`fencing`).
_held: contextvars.ContextVar[tuple[Mapping[tuple[str, str], leases.Lease], ...]] = (
    contextvars.ContextVar("loom_held_entry_leases", default=())
)


@contextlib.contextmanager
def fencing(*held: Mapping[tuple[str, str], leases.Lease]) -> Iterator[None]:
    """Run the block with `entry_fenced` fencing each entry by every lease the maps `held`
    hold for it: for a pass that holds the leases of many entries (its refresh leases, the
    copy claims of its shared branches) and runs their units in turn."""
    token = _held.set(held)
    try:
        yield
    finally:
        _held.reset(token)


def entry_fenced(org: str, namespace: str) -> contextlib.AbstractContextManager[None]:
    """`fenced` by the entry's leases the enclosing `fencing` holds; nothing without one."""
    return fenced(*(m.get((org, namespace)) for m in _held.get()))


@contextlib.asynccontextmanager
async def holding(lease: leases.Lease) -> AsyncIterator[None]:
    """Hold `lease` renewed and fenced for the block, released after; `EntryLockLost` once
    it is lost."""
    try:
        async with lease.renewed():
            with fenced(lease):
                yield
    except leases.LeaseLost as e:
        raise EntryLockLost(lease.name) from e


def pass_lease_name(kind: str, org: str, namespace: str) -> str:
    """The lease `pass_lease` takes for `kind`."""
    return f"{kind}:{_part(org)}/{_part(namespace)}"


@contextlib.asynccontextmanager
async def pass_lease(kind: str, org: str, namespace: str) -> AsyncIterator[None]:
    """Hold the entry's `<kind>:<org>/<namespace>` lease for the block, renewed and fencing
    the code store's writes: without waiting and without the host's file, `EntryLockHeld`
    at once when another process holds it."""
    lease = await _take_lease(
        org, namespace, wait=False, name=pass_lease_name(kind, org, namespace)
    )
    async with holding(lease):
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
        async with holding(lease):
            yield path
    finally:
        os.close(fd)  # closing the only fd releases the flock
