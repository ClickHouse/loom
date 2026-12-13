"""Deployment-wide leases on ClickHouse: one holder of a name at a time, across
every Loom process.

A lease is one key of the KeeperMap table `loom._migration_lock` under
`keeper_map_strict_mode = 1`: of two INSERTs of a key one lands, and an UPDATE
checks the znode version, so of two takers of an expired key one wins. A contender
reads the key first and inserts only when there is none (`expect_free`: inserts
first, for a name almost never held). Loom requires a Keeper
(`server.core.schema.migrate_lease.KeeperRequired`): ClickHouse offers no atomic
arbitration without one.

Expiry is judged on the ClickHouse server's clock. A holder renews every sixth of
the TTL (a twelfth after a failed renewal), gives each attempt at most a twelfth of
the TTL, and counts the lease lost half the TTL after the last renewal it saw land,
before another process can take it over. There are no fencing tokens: a statement
already sent still lands.

`cluster_lease` holds a name for a block and cancels the block once the lease is
lost, `cluster_leases` several names; `take` returns a `Lease` to release yourself.
`holding` is a claim: a check-then-insert (a sign-up's "is the name free", an OAuth
code's "not consumed yet") runs under it, so two replicas inside ClickHouse's
visibility lag cannot both pass the check. The boot migrator and the
supervisor's lease thread block, and use `server.core.schema.migrate_lease`, which
runs the same statements on a synchronous client.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import socket
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from server.core.background import TaskSet
from server.core.errors import BackendUnavailableError
from server.core.logging_config import log_value
from server.core.shielded import finish_cleanup

log = logging.getLogger("loom.leases")

LOCK_TABLE = "loom._migration_lock"

ENGINE_SQL = (
    "SELECT engine FROM system.tables WHERE database = currentDatabase() AND name = {table:String}"
)

_STRICT = "SETTINGS keeper_map_strict_mode = 1"
_STALE = "(renewed_at + toIntervalSecond(ttl_s)) < now64(3)"
LOCK_HOLDER = (
    f"SELECT holder, acquired_at, ttl_s, {_STALE} AS stale "
    f"FROM {LOCK_TABLE} WHERE name = {{name:String}}"
)
LOCK_INSERT = (
    f"INSERT INTO {LOCK_TABLE} (name, holder, acquired_at, renewed_at, ttl_s, build_commit) "
    f"{_STRICT}, async_insert = 0 "
    "VALUES ({name:String}, {me:String}, now64(3), now64(3), {ttl:UInt32}, {commit:String})"
)
# The staleness test sits in the WHERE, so it is evaluated on the znode version
# the CAS checks: a holder that renewed a moment ago is not taken over.
LOCK_TAKEOVER = (
    f"ALTER TABLE {LOCK_TABLE} UPDATE holder = {{me:String}}, acquired_at = now64(3), "
    "renewed_at = now64(3), ttl_s = {ttl:UInt32}, build_commit = {commit:String} "
    "WHERE name = {name:String} AND holder = {old:String} "
    f"AND {_STALE} {_STRICT}"
)
LOCK_RENEW = (
    f"ALTER TABLE {LOCK_TABLE} UPDATE renewed_at = now64(3) "
    f"WHERE name = {{name:String}} AND holder = {{me:String}} {_STRICT}"
)
LOCK_RELEASE = (
    f"ALTER TABLE {LOCK_TABLE} DELETE "
    f"WHERE name = {{name:String}} AND holder = {{me:String}} {_STRICT}"
)
# A wave of names one holder takes together: a strict multi-row insert lands every key
# or none, so the wave is taken only when no key is held.
# A live holder of any of the names sorts first: one is enough to refuse the wave.
LOCK_ANY_HELD = (
    f"SELECT name, {_STALE} AS stale FROM {LOCK_TABLE} "
    "WHERE name IN {names:Array(String)} ORDER BY stale LIMIT 1"
)
LOCK_INSERT_WAVE = (
    f"INSERT INTO {LOCK_TABLE} (name, holder, acquired_at, renewed_at, ttl_s, build_commit) "
    f"{_STRICT}, async_insert = 0 "
    "SELECT arrayJoin({names:Array(String)}), {me:String}, now64(3), now64(3), "
    "{ttl:UInt32}, {commit:String}"
)
LOCK_RELEASE_WAVE = (
    f"ALTER TABLE {LOCK_TABLE} DELETE "
    f"WHERE name IN {{names:Array(String)}} AND holder = {{me:String}} {_STRICT}"
)


class LeaseBusy(Exception):
    """Another holder keeps the lease. `holder`: who held it when the last attempt read
    the key (`take(raise_busy=True)`), None when it read none or the raiser does not say."""

    def __init__(self, name: str, holder: str | None = None) -> None:
        super().__init__(name)
        self.name = name
        self.holder = holder


class LeaseLost(Exception):
    """The lease was lost while its block ran: another process may hold it now."""


class LeaseUnavailable(BackendUnavailableError):
    """The lease store did not answer: a lease nobody could confirm is not held."""


def default_holder() -> str:
    return f"{socket.gethostname()[:64]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def key_exists(e: BaseException) -> bool:
    return "Node exists" in str(e)


def lost_race(e: BaseException) -> bool:
    return "Bad version" in str(e) or "KEEPER_EXCEPTION" in str(e)


def _pause(seconds: float, jitter: bool) -> float:
    """`seconds`, or with `jitter` a uniform draw from its upper half: contenders that
    started together stop polling in step."""
    return seconds * random.uniform(0.5, 1.0) if jitter else seconds


def _client(ch: Any) -> Any:
    if ch is not None:
        return ch
    from server.core.ch import get_client

    return get_client()


class Lease:
    """One holder's lease on `name`, a Keeper key. `may_take_over(holder)` is asked
    before an expired key is taken from `holder`."""

    def __init__(
        self,
        name: str,
        *,
        ttl_s: float,
        ch: Any = None,
        holder: str | None = None,
        may_take_over: Callable[[str], Awaitable[bool]] | None = None,
        expect_free: bool = False,
    ) -> None:
        self.name = name
        self.ttl_s = ttl_s
        self.ch = _client(ch)
        self.holder = holder or default_holder()
        self.may_take_over = may_take_over
        self.expect_free = expect_free
        self.lost = False
        # Who held the key when the last attempt that failed read it.
        self.blocker: str | None = None
        # When the last attempt or renewal that landed was sent (monotonic).
        self._renewed = 0.0
        # Whether a statement that may have written my key was sent.
        self._sent = False
        self._renewer: asyncio.Task[None] | None = None
        # The leases taken with this one in one insert (`take_free`): releasing any of
        # them releases them all, in one statement.
        self.wave: list[Lease] | None = None

    @property
    def held(self) -> bool:
        """Still ours: not lost, and renewed within half the TTL. No ClickHouse call."""
        return not self.lost and time.monotonic() - self._renewed < self.ttl_s / 2

    @property
    def renewed_at(self) -> float:
        """When the attempt or renewal that last landed was sent (monotonic): the
        key's TTL runs from no earlier than this."""
        return self._renewed

    async def attempt(self) -> bool:
        """One try at taking the lease."""
        sent = time.monotonic()
        won = await self._keeper_attempt()
        if won:
            self._renewed = sent
        return won

    async def renew(self) -> bool:
        """Re-stamp the lease; False once another holder has it or it expired."""
        sent = time.monotonic()
        ours = await self._keeper_renew()
        if ours:
            self._renewed = sent
        return ours

    async def release(self) -> None:
        """Give the lease up; never raises (an unreleased lease expires by its TTL)."""
        if self._renewer is not None:
            self._renewer.cancel()
        if self.wave is not None:
            await release_wave(self.wave)  # the first of the wave releases it all
            return
        if not self._sent:
            return
        try:
            await self.ch.execute(LOCK_RELEASE, params=self._params())
            self._sent = False
        except Exception as e:  # noqa: BLE001 — the lease expires by its TTL
            log.warning(
                "lease %s: release failed (%s); it expires by its TTL",
                log_value(self.name),
                log_value(e),
            )

    def let_expire(self) -> None:
        """Stop renewing and leave the key to expire by its TTL, judged on the
        server's clock: `release` then deletes nothing. For a holder that cannot
        tell whether its last write will still land, so no other process may
        start on what the lease guards until that write has landed or stopped."""
        if self._renewer is not None:
            self._renewer.cancel()
        self._sent = False

    def keep_renewed(self, on_lost: Callable[[], Any] | None = None) -> None:
        """Renew from a task until `release`; call `on_lost` once the lease is lost."""
        self._renewer = asyncio.create_task(self._renew_loop(on_lost), name=f"lease {self.name}")

    @asynccontextmanager
    async def renewed(self) -> AsyncIterator[Lease]:
        """Run the block with the lease renewed, and release it after, to the end even
        when the block's task is cancelled meanwhile. Once the lease is lost the block
        is cancelled and LeaseLost raised."""
        body = asyncio.current_task()
        self.keep_renewed(on_lost=body.cancel if body is not None else None)
        try:
            yield self
        except asyncio.CancelledError:
            if self.lost and body is not None and body.uncancel() == 0:
                raise LeaseLost(self.name) from None
            raise
        finally:
            # stopped here, not in the release's task: no loss cancels a block that ended
            if self._renewer is not None:
                self._renewer.cancel()
            # a deadline that lands on the release would hold the name until its TTL
            await release_shielded(self)

    async def _renew_loop(self, on_lost: Callable[[], Any] | None) -> None:
        pause = self.ttl_s / 6
        while True:
            deadline = self._renewed + self.ttl_s / 2
            await asyncio.sleep(max(0.0, min(pause, deadline - time.monotonic())))
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                # one attempt gets a twelfth of the TTL, so a call that hangs leaves room
                # for retries before half the TTL has passed
                if not await asyncio.wait_for(self.renew(), min(left, self.ttl_s / 12)):
                    break
                pause = self.ttl_s / 6
            except Exception as e:  # noqa: BLE001 — retried until half the TTL has passed
                log.warning(
                    "lease %s: renewal failed: %s: %s",
                    log_value(self.name),
                    type(e).__name__,
                    log_value(e),
                )
                pause = self.ttl_s / 12
        self.lost = True
        log.error("lease %s lost: another process may hold it now", log_value(self.name))
        if on_lost is not None:
            on_lost()

    # -- Keeper key --------------------------------------------------------------

    def _params(self, **extra: Any) -> dict[str, Any]:
        return {
            "name": self.name,
            "me": self.holder,
            "ttl": math.ceil(self.ttl_s),
            "commit": "",
            **extra,
        }

    async def _holder_row(self) -> tuple[str, bool] | None:
        row = await self.ch.query_one(LOCK_HOLDER, {"name": self.name})
        return None if row is None else (str(row["holder"]), bool(row["stale"]))

    async def _keeper_attempt(self) -> bool:
        row = None if self.expect_free else await self._holder_row()
        if row is None:
            self._sent = True
            try:
                await self.ch.execute(LOCK_INSERT, params=self._params())
                return True
            except Exception as e:
                if not key_exists(e):
                    raise
                self._sent = False
            row = await self._holder_row()
            if row is None:  # released between the insert and the read
                self.blocker = None
                return False
        holder, stale = row
        if holder == self.holder:  # an insert that landed, or renewals that lapsed
            return await self._keeper_renew()
        self.blocker = holder
        if not stale or (self.may_take_over is not None and not await self.may_take_over(holder)):
            return False
        self._sent = True
        try:
            await self.ch.execute(LOCK_TAKEOVER, params=self._params(old=holder))
        except Exception as e:
            if not lost_race(e):
                raise
        after = await self._holder_row()
        won = after == (self.holder, False)
        if not won:  # another take won the race
            self.blocker = None if after is None else after[0]
        self._sent = won
        if won:
            log.info(
                "lease %s: took over from %s (stopped renewing)",
                log_value(self.name),
                log_value(holder),
            )
        return won

    async def _keeper_renew(self) -> bool:
        await self.ch.execute(LOCK_RENEW, params=self._params())
        return await self._holder_row() == (self.holder, False)


async def take(
    name: str,
    *,
    ttl_s: float,
    wait_s: float = 0.0,
    poll_s: float = 0.1,
    poll_max_s: float = 2.0,
    renew: bool = False,
    ch: Any = None,
    holder: str | None = None,
    may_take_over: Callable[[str], Awaitable[bool]] | None = None,
    expect_free: bool = False,
    raise_busy: bool = False,
    on_wait: Callable[[str], None] | None = None,
    jitter: bool = False,
) -> Lease | None:
    """The lease on `name`, or None while another holder keeps it past `wait_s`
    (`raise_busy`: LeaseBusy naming the holder the last attempt read). `renew` keeps it
    renewed until `release`. `on_wait` hears each new holder an attempt finds, once;
    it must not raise. Each pause between attempts grows from `poll_s` by half up to
    `poll_max_s`; `jitter` draws it from its upper half. Raises LeaseUnavailable when
    the store cannot answer."""
    until = time.monotonic() + wait_s
    lease: Lease | None = None
    announced: str | None = None
    try:
        lease = Lease(
            name,
            ttl_s=ttl_s,
            ch=ch,
            holder=holder,
            may_take_over=may_take_over,
            expect_free=expect_free,
        )
        # No attempt starts after the wait, however late we woke; 0 is one attempt.
        won = await lease.attempt() if wait_s <= 0 or time.monotonic() < until else False
        while not won:
            if on_wait is not None and lease.blocker not in (None, announced):
                announced = lease.blocker
                on_wait(announced)
            if (left := until - time.monotonic()) <= 0:
                break
            await asyncio.sleep(_pause(min(poll_s, left), jitter))
            if time.monotonic() >= until:
                break
            poll_s = min(poll_s * 1.5, poll_max_s)
            won = await lease.attempt()
    except BaseException as e:
        if lease is not None:
            # A failed statement may have landed; caller cancellation must wait
            # for this release even when the backend failed before the caller.
            await finish_cleanup(lease.release(), name="lease.take.release")
        if isinstance(e, Exception):
            raise LeaseUnavailable("the lease store did not answer", operation=name) from e
        raise
    if not won:
        await lease.release()  # a key my attempt may have written
        if raise_busy:
            raise LeaseBusy(name, lease.blocker)
        return None
    if renew:
        lease.keep_renewed()
    return lease


async def take_free(names: list[str], *, ttl_s: float, ch: Any = None) -> list[Lease] | None:
    """The leases on `names`, taken together by one holder in one insert. LeaseBusy,
    naming the key, when another holder keeps one live: the wave cannot be taken whole,
    and key by key it would take the free keys only to release them. None when a held
    key is stale or the insert found one taken since the read: the caller takes those
    one by one, which takes a stale key over. Never renewed, as a claim; the first
    `release` of one releases them all. Raises LeaseUnavailable when the store cannot
    answer."""
    client = _client(ch)
    holder = default_holder()
    try:
        row = await client.query_one(LOCK_ANY_HELD, {"names": names})
    except Exception as e:
        raise LeaseUnavailable("the lease store did not answer", operation=names[0]) from e
    if row is not None:
        if not row["stale"]:
            raise LeaseBusy(str(row["name"]))
        return None
    wave = [Lease(n, ttl_s=ttl_s, ch=client, holder=holder) for n in names]
    try:
        sent = time.monotonic()
        for lease in wave:
            lease._sent = True
        try:
            params = {"names": names, "me": holder, "ttl": math.ceil(ttl_s), "commit": ""}
            await client.execute(LOCK_INSERT_WAVE, params=params)
        except Exception as e:
            if not key_exists(e):
                raise
            # A retry of an insert that landed reads as taken too: delete what is ours
            await finish_cleanup(release_wave(wave), name="lease.take_free.release")
            return None
    except BaseException as e:
        # A failed insert may have landed; caller cancellation waits for this release.
        await finish_cleanup(release_wave(wave), name="lease.take_free.release")
        if isinstance(e, Exception):
            raise LeaseUnavailable("the lease store did not answer", operation=names[0]) from e
        raise
    for lease in wave:
        lease._renewed = sent
        lease.wave = wave
    return wave


async def release_wave(wave: list[Lease]) -> None:
    """Release the leases one holder took together, in one statement; never raises (an
    unreleased lease expires by its TTL). A lease left to expire is not deleted."""
    sent = [lease for lease in wave if lease._sent]
    if not sent:
        return
    for lease in sent:  # the wave's other releases, running beside this one, send nothing
        lease._sent = False
    try:
        await sent[0].ch.execute(
            LOCK_RELEASE_WAVE,
            params={"names": [lease.name for lease in sent], "me": sent[0].holder},
        )
    except Exception as e:  # noqa: BLE001 — the leases expire by their TTL
        log.warning(
            "leases %s and %d more: release failed (%s); they expire by their TTL",
            log_value(sent[0].name),
            len(sent) - 1,
            log_value(e),
        )


@asynccontextmanager
async def cluster_lease(name: str, *, ttl_s: float, **options: Any) -> AsyncIterator[Lease]:
    """Hold `name` for the block, renewed (`options` as for `take`). LeaseBusy, naming
    the holder the last attempt read, when another holder keeps it past `wait_s`,
    LeaseUnavailable when the store cannot answer; once the lease is lost the block is
    cancelled and LeaseLost raised."""
    lease = await take(name, ttl_s=ttl_s, raise_busy=True, **options)
    # Never taken: with raise_busy, take raises LeaseBusy instead of answering None. The
    # check narrows the type; an overload pair on `take` would repeat its eleven keyword
    # parameters twice to save these two lines.
    if lease is None:
        raise LeaseBusy(name)
    async with lease.renewed():
        yield lease


@asynccontextmanager
async def cluster_leases(
    names: list[str], *, ttl_s: float, **options: Any
) -> AsyncIterator[list[Lease]]:
    """Hold every name of `names` for the block, as `cluster_lease` holds one. They are
    taken in sorted order, so of two holders that share names neither holds one the
    other waits for while it waits for one the other holds. When the block raises, each
    lease is left to expire (`Lease.let_expire`): a statement the block sent may still
    land, and no other holder may start before it has landed or stopped."""
    async with AsyncExitStack() as stack:
        held = [
            await stack.enter_async_context(cluster_lease(name, ttl_s=ttl_s, **options))
            for name in sorted(names)
        ]
        try:
            yield held
        except BaseException:
            for lease in held:
                lease.let_expire()
            raise


async def _live_holder_name(name: str, ch: Any) -> str | None:
    """Who holds `name` with a renewal that has not lapsed, on the store's clock."""
    row = await _client(ch).query_one(LOCK_HOLDER, {"name": name})
    return None if row is None or row["stale"] else str(row["holder"])


async def held_by(name: str, holder: str, *, ch: Any = None) -> bool:
    """Whether `holder` holds `name` now, on the store's clock: a third party's
    fence for work a holder hands off. LeaseUnavailable when the store cannot answer."""
    try:
        live = await _live_holder_name(name, ch)
    except Exception as e:
        # The driver's text can carry a statement or the server's address: logged only.
        log.warning("lease %s: the holder read failed: %s: %s", name, type(e).__name__, e)
        raise LeaseUnavailable("the lease store did not answer", operation=name) from e
    return live == holder


async def has_live_holder(name: str, *, ch: Any = None) -> bool:
    """Whether some holder keeps `name` with a renewal that has not lapsed, on
    the store's clock. The driver's error goes to the caller, which logs it."""
    return await _live_holder_name(name, ch) is not None


# Releases run under a shield, kept referenced until they finish.
_releases = TaskSet()


async def release_shielded(lease: Lease) -> None:
    """Release `lease` to its end even when the caller is cancelled, again and again
    (anyio repeats a cancellation): a release cut off would hold the name until its TTL."""
    await asyncio.shield(_releases.spawn(lease.release(), name=f"lease {lease.name} release"))


# The block a claim covers ends within this share of its TTL, each statement within
# `_STATEMENT_SHARE`: a claim is never renewed, so its work must end before another
# process may take it over.
_WORK_SHARE = 0.4
_STATEMENT_SHARE = 0.15


def work_left(lease: Lease, ttl_s: float) -> float:
    """Seconds left for the work under `lease` (`_WORK_SHARE` of its TTL), counted
    from when its winning attempt was sent."""
    return lease.renewed_at + ttl_s * _WORK_SHARE - time.monotonic()


def claim_ttl_s(work_s: float) -> float:
    """The TTL of a claim whose block needs `work_s` seconds (`_WORK_SHARE`)."""
    return work_s / _WORK_SHARE


def statement_bound(ttl_s: float) -> float:
    """Each statement's bound under a claim of `ttl_s` (`_STATEMENT_SHARE`)."""
    return max(1.0, ttl_s * _STATEMENT_SHARE)


class ClaimExpired(LeaseUnavailable):
    """The work under a claim did not finish well inside its TTL: it was cut off."""


@asynccontextmanager
async def holding(
    name: str,
    *,
    ttl_s: float,
    wait_s: float = 0.0,
    ch: Any = None,
    settle_writes: bool = False,
) -> AsyncIterator[bool]:
    """Claim `name` for the block, waiting up to `wait_s`: yields True when this
    caller has it, False when another holder keeps it. LeaseUnavailable when the
    store cannot answer, ClaimExpired when a held block runs past `_WORK_SHARE` of
    the TTL.

    With `settle_writes`, every INSERT must end before the claim's server-side TTL, and
    an unanswered fenced write keeps the key until safe expiry: a client cancellation or
    lost reply cannot release it early, so the next holder cannot scrub raw history
    before an older send has ended.
    """
    lease = await take(name, ttl_s=ttl_s, wait_s=wait_s, ch=ch)
    if lease is None:
        yield False
        return
    async with _claim_block([lease], name, ttl_s=ttl_s, settle_writes=settle_writes):
        yield True


@asynccontextmanager
async def holding_all(
    names: Sequence[str],
    *,
    ttl_s: float,
    wait_s: float = 0.0,
    ch: Any = None,
    settle_writes: bool = False,
    poll_s: float = 0.1,
    poll_max_s: float = 2.0,
    jitter: bool = False,
    wave_max: int = 100,
) -> AsyncIterator[bool]:
    """`holding` for several names: every name (sorted, each once) is held for the
    block, or none is and the block sees False. The names are taken in sorted order in
    waves of `wave_max`, each wave in one strict insert (`take_free`); a wave another
    holder keeps is tried again with growing, optionally jittered pauses until
    `wait_s`, and a wave with a stale key (or whose insert raced) is taken key by key in
    order, which takes a stale key over. Waves already held stay held while a later one
    waits: every taker goes in the same order, so no two wait on each other.
    LeaseUnavailable when the store cannot answer; the block is bounded as `holding`'s."""
    ordered = sorted(set(names))
    if not ordered:
        yield True
        return
    waiting = _Waiting(time.monotonic() + wait_s, poll_s, poll_max_s, jitter)
    held: list[Lease] = []
    try:
        for start in range(0, len(ordered), wave_max):
            got = await _take_wave(ordered[start : start + wave_max], ttl_s, ch, waiting)
            if got is None:  # busy past the wait
                break
            held += got
    except BaseException:
        await finish_cleanup(_release_held(held), name="leases.holding_all.release")
        raise
    if len(held) < len(ordered):
        await _release_held(held)
        yield False
        return
    async with _claim_block(held, ordered[0], ttl_s=ttl_s, settle_writes=settle_writes):
        yield True


@dataclass(frozen=True)
class _Waiting:
    """How long the takes of one claim of several names wait, and their pauses."""

    until: float
    poll_s: float
    poll_max_s: float
    jitter: bool

    def left(self) -> float:
        return max(0.0, self.until - time.monotonic())

    async def take(self, name: str, ttl_s: float, ch: Any) -> Lease | None:
        return await take(
            name,
            ttl_s=ttl_s,
            wait_s=self.left(),
            ch=ch,
            poll_s=self.poll_s,
            poll_max_s=self.poll_max_s,
            jitter=self.jitter,
        )


async def _take_wave(
    wave: list[str], ttl_s: float, ch: Any, waiting: _Waiting
) -> list[Lease] | None:
    """The leases on `wave`, or None when another holder keeps one past the wait."""
    if len(wave) == 1:
        lease = await waiting.take(wave[0], ttl_s, ch)
        return None if lease is None else [lease]
    pause = waiting.poll_s
    while True:
        try:
            together = await take_free(wave, ttl_s=ttl_s, ch=ch)
        except LeaseBusy:
            pass
        else:
            if together is not None:
                return together
            return await _take_one_by_one(wave, ttl_s, ch, waiting)
        if waiting.left() <= 0:
            return None
        await asyncio.sleep(_pause(min(pause, waiting.left()), waiting.jitter))
        pause = min(pause * 1.5, waiting.poll_max_s)


async def _take_one_by_one(
    wave: list[str], ttl_s: float, ch: Any, waiting: _Waiting
) -> list[Lease] | None:
    """The leases on `wave` taken in order, for a wave with a stale key (taken over) or
    whose insert raced; None, with the taken ones released, when one stays busy."""
    taken: list[Lease] = []
    try:
        for name in wave:
            lease = await waiting.take(name, ttl_s, ch)
            if lease is None:
                await _release_held(taken)
                return None
            taken.append(lease)
    except BaseException:
        await finish_cleanup(_release_held(taken), name="leases.take_one_by_one.release")
        raise
    return taken


async def _release_held(held: list[Lease]) -> None:
    """Release every lease of `held`: a wave's first release sends the delete for all of
    it (`Lease.release`), and the others find nothing sent."""
    await asyncio.gather(*(release_shielded(lease) for lease in held))


@asynccontextmanager
async def _claim_block(
    held: list[Lease], name: str, *, ttl_s: float, settle_writes: bool
) -> AsyncIterator[None]:
    """The block one claim covers, for one lease or several taken for it: it ends
    `_WORK_SHARE` of the TTL after the earliest winning attempt was sent (with
    `settle_writes`, early enough that every insert ends before the TTL), each statement
    within `_STATEMENT_SHARE`; ClaimExpired past that, LeaseUnavailable when a send is
    unanswered at the end, whose keys are then left to expire. Releases every lease, to
    its end even when cancelled."""
    from server.core import rmt_carry
    from server.core.ch import statement_timeout

    # From when the earliest winning attempt was sent, not when its reply came: a reply
    # held up past the TTL must not open the block beside the claim's next holder.
    end = time.monotonic() + min(work_left(lease, ttl_s) for lease in held)
    if settle_writes:
        renewed = min(lease.renewed_at for lease in held)
        with statement_timeout(statement_bound(ttl_s)):
            end = min(end, renewed + ttl_s - rmt_carry.send_bound_s())
    pending: set[str] = set()
    try:
        left = end - time.monotonic()
        if left <= 0:
            raise TimeoutError
        async with asyncio.timeout(left):
            with statement_timeout(statement_bound(ttl_s)):
                if settle_writes:
                    with rmt_carry.claim_writes(end) as pending:
                        yield
                    if pending:
                        raise LeaseUnavailable("claim has unanswered writes", operation=name)
                else:
                    yield
    except TimeoutError as e:
        raise ClaimExpired(
            f"the work under claim {name} did not finish in time", operation=name
        ) from e
    finally:
        if pending:
            for lease in held:
                lease.let_expire()
        await _release_held(held)


# KeeperMap keys their writer deletes, unless it died first: per table, the delete of
# the dead ones.
DEAD_KEYS = {
    "_migration_lock": (
        f"ALTER TABLE {LOCK_TABLE} DELETE "
        f"WHERE (renewed_at + toIntervalSecond(ttl_s)) < now64(3) - toIntervalHour(1) {_STRICT}"
    ),
    # Slot keys of projections that died; a namespace's write key stays (it is raised
    # by UPDATE alone once a process has seen it).
    "graph_projections": (
        "ALTER TABLE loom.graph_projections DELETE "
        f"WHERE finished = 0 AND started_at < now64(3) - toIntervalDay(1) {_STRICT}"
    ),
}


async def sweep_dead_keys(ch: Any = None) -> int:
    """Delete the dead keys of every KeeperMap table in `DEAD_KEYS`; the number of
    tables swept. A key written meanwhile fails the delete ("Bad version"): the next
    sweep retries."""
    ch = _client(ch)
    for sql in DEAD_KEYS.values():
        await ch.execute(sql)
    return len(DEAD_KEYS)


__all__ = [
    "LOCK_TABLE",
    "Lease",
    "LeaseBusy",
    "LeaseLost",
    "LeaseUnavailable",
    "cluster_lease",
    "default_holder",
    "has_live_holder",
    "held_by",
    "holding",
    "holding_all",
    "key_exists",
    "lost_race",
    "sweep_dead_keys",
    "take",
]
