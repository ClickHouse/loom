"""Bound server sends before an unrenewed lease can be taken over."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any

from server.core import leases, rmt_carry
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError, LoomServerError
from server.core.shielded import finish_cleanup
from server.settings import settings

log = logging.getLogger(__name__)


class FenceUnavailableError(BackendUnavailableError):
    """The writer cannot enter because its holder is busy or its lease expired.

    `kind` says which, for the logs: 'busy' (a key is held), 'lease_expired' or
    'admission_deadline' (the admission's wait ran out). `fence` is the short id
    (`fence_id`) of the busy key, or of the last one an admission met."""

    def __init__(self, message: str = "", *, kind: str = "", fence: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.fence = fence


_DIGEST_NAME = re.compile(r"[^/]+/([0-9a-f]{64})/(\d+)")


def fence_id(name: str) -> str:
    """A fence's id for a log line: '<first 8 hex>/<stripe>' for a name made of a digest
    and a stripe (`memory_refusal/<sha256>/<n>`), '' for any other, which can name an org."""
    match = _DIGEST_NAME.fullmatch(name)
    return f"{match[1][:8]}/{match[2]}" if match else ""


def cause_summary(error: BaseException) -> str:
    """`error_summary`, with what a fence or lease error says of its cause: a fence
    refusal's kind and fence id, the fence id of a lease the lease store did not answer
    for (its operation is the lease's name, never logged), or another Loom error's
    operation, unless it names a lease."""
    out = error_summary(error)
    if isinstance(error, FenceUnavailableError):
        if error.kind:
            out += f" kind={error.kind}"
        if error.fence:
            out += f" fence={error.fence}"
    elif isinstance(error, leases.LeaseUnavailable):
        out += f" kind=lease_store fence={fence_id(str(error.extra.get('operation') or ''))}"
    elif isinstance(error, LoomServerError):
        operation = str(error.extra.get("operation") or "")
        if operation and "/" not in operation:
            out += f" operation={operation}"
    return out


# The fence admissions of the sends in a `counting_admission` block: each one's seconds,
# and the last busy fence it met ('' for none). Process-local, for a log line.
_admissions: ContextVar[list[tuple[float, str]] | None] = ContextVar(
    "lease_writes_admissions", default=None
)


@contextmanager
def counting_admission() -> Iterator[list[tuple[float, str]]]:
    """Record every fence admission in the block, the sends it gathers included, in the
    list it yields: (seconds waited, whether admitted or not; the last busy fence it met)."""
    waits: list[tuple[float, str]] = []
    token = _admissions.set(waits)
    try:
        yield waits
    finally:
        _admissions.reset(token)


def _wave_size() -> int:
    cap = settings.ch_write_fence_concurrency
    return min(cap, settings.ch_pool_maxsize) if settings.ch_pool_maxsize > 0 else cap


def lease_ttl_s(send_bound_s: float) -> float:
    """Keep the last admitted send's finish bound before an unrenewed lease expires."""
    return max(60.0, (send_bound_s + 5.0) / 0.6)


@asynccontextmanager
async def fenced(name: str, *, ch: Any = None) -> AsyncIterator[Callable[[bool], None]]:
    """Mark uncertain before a send and clear only after its completion is known.

    An uncertain send retains the durable holder until every admitted server send
    has finished or expired. Every eraser of the written table takes this lease too.
    """
    async with fenced_many([name], ch=ch) as mark:
        yield mark


async def _settle_tasks(
    tasks: list[asyncio.Task[leases.Lease | BaseException | None]], held: list[leases.Lease]
) -> None:
    settled = await asyncio.gather(*tasks, return_exceptions=True)
    held.extend(r for r in settled if r is not None and not isinstance(r, BaseException))


async def _take_all(names: list[str], ttl: float, ch: Any) -> list[leases.Lease]:
    async def take(name: str) -> leases.Lease | BaseException | None:
        try:
            return await leases.take(name, ttl_s=ttl, ch=ch)
        except BaseException as error:  # noqa: BLE001 — preserve the first backend refusal, including cancellation
            return error

    held: list[leases.Lease] = []
    try:
        size = _wave_size()
        for start in range(0, len(names), size):
            wave = names[start : start + size]
            if len(wave) > 1:
                # none held, the usual case: one read and one insert for the wave
                try:
                    together = await leases.take_free(wave, ttl_s=ttl, ch=ch)
                except leases.LeaseBusy as busy:
                    raise FenceUnavailableError(
                        "a previous leased write is still settling",
                        kind="busy",
                        fence=fence_id(busy.name),
                    ) from None
                if together is not None:
                    held.extend(together)
                    continue
            tasks = [asyncio.create_task(take(name)) for name in wave]
            try:
                # Only this finally cancels acquisition tasks, once each. Repeated
                # caller cancellation must not interrupt a take's own release.
                gathered = asyncio.gather(*tasks, return_exceptions=True)
                results = await asyncio.shield(gathered)
                for name, result in zip(wave, results, strict=True):
                    if isinstance(result, BaseException):
                        raise result
                    if result is None:
                        raise FenceUnavailableError(
                            "a previous leased write is still settling",
                            kind="busy",
                            fence=fence_id(name),
                        )
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await finish_cleanup(_settle_tasks(tasks, held), name="lease_writes.settle")
        return held
    except BaseException:
        await finish_cleanup(_release_all(held), name="lease_writes.release")
        raise


async def _release_all(held: list[leases.Lease]) -> None:
    size = _wave_size()
    for start in range(0, len(held), size):
        await asyncio.gather(
            *(leases.release_shielded(lease) for lease in held[start : start + size])
        )


def _work_deadlines(held: list[leases.Lease], ttl: float) -> tuple[float, float]:
    # Sample both clocks before work_left: a suspension cannot extend the holder.
    loop_now = asyncio.get_running_loop().time()
    send_now = time.monotonic()
    left = min(leases.work_left(lease, ttl) for lease in held)
    if left <= 0:
        raise FenceUnavailableError("the write lease expired", kind="lease_expired")
    return loop_now + left, send_now + left


async def _admit(names: list[str], ttl: float, ch: Any, wait_s: float) -> list[leases.Lease]:
    """The leases on `names`, retried while a key is busy for up to `wait_s`. The wait,
    and the last busy fence met, go to `counting_admission`'s list when one is set."""
    started = time.monotonic()
    busy: list[str] = []
    try:
        return await _admit_within(names, ttl, ch, wait_s, busy)
    finally:
        waits = _admissions.get()
        if waits is not None:
            waits.append((time.monotonic() - started, busy[-1] if busy else ""))


async def _admit_within(
    names: list[str], ttl: float, ch: Any, wait_s: float, busy: list[str]
) -> list[leases.Lease]:
    if wait_s <= 0:
        try:
            return await _take_all(names, ttl, ch)
        except FenceUnavailableError as e:
            busy.append(e.fence)
            raise

    loop = asyncio.get_running_loop()
    loop_until = loop.time() + wait_s
    until = time.monotonic() + wait_s
    deadline = asyncio.timeout_at(loop_until)
    held: list[leases.Lease] = []
    admitted = False

    def left() -> float:
        return min(until - time.monotonic(), loop_until - loop.time())

    def past_deadline() -> FenceUnavailableError:
        return FenceUnavailableError(
            "write fence admission exceeded its deadline",
            kind="admission_deadline",
            fence=busy[-1] if busy else "",
        )

    try:
        async with deadline:
            while True:
                if left() <= 0:
                    raise past_deadline()
                try:
                    held = await _take_all(names, ttl, ch)
                except FenceUnavailableError as e:
                    busy.append(e.fence)
                    remaining = left()
                    if remaining <= 0:
                        raise
                    # Release partial batches before waiting for overlapping keys.
                    await asyncio.sleep(min(0.1, remaining))
                    continue
                # A completed take need not yield to the timeout after suspension.
                if left() <= 0:
                    raise past_deadline()
                break
        admitted = True
        return held
    except TimeoutError:
        if not deadline.expired():
            raise
        raise past_deadline() from None
    finally:
        if held and not admitted:
            await finish_cleanup(_release_all(held), name="lease_writes.release")


@asynccontextmanager
async def fenced_many(
    names: list[str], *, ch: Any = None, wait_s: float = 0.0
) -> AsyncIterator[Callable[[bool], None]]:
    """Admit keys in bounded waves and fence sends before the earliest holder expires.
    A send left uncertain leaves its leases to expire, and logs why."""
    ttl = lease_ttl_s(rmt_carry.send_bound_s())
    held = await _admit(names, ttl, ch, wait_s)
    admitted_at = time.monotonic()
    uncertain = False
    cause: BaseException | None = None

    def mark_uncertain(value: bool) -> None:
        nonlocal uncertain
        uncertain = value

    try:
        loop_deadline, send_deadline = _work_deadlines(held, ttl)
        deadline = asyncio.timeout_at(loop_deadline)
        try:
            async with deadline:
                with rmt_carry.under_lease(send_deadline):
                    yield mark_uncertain
        except TimeoutError:
            if not deadline.expired():
                raise
            raise BackendUnavailableError(
                "the fenced write exceeded its deadline; retry shortly",
                operation="leased_write",
                outcome_unknown=uncertain,
            ) from None
    except BaseException as e:
        cause = e
        raise
    finally:
        if uncertain:
            # Until their TTL runs out, every other send on these fences is refused busy.
            ids = [i for i in (fence_id(lease.name) for lease in held) if i]
            log.warning(
                "lease_writes: fences left to expire: fences=%d ids=%s held_s=%.2f ttl_s=%.0f"
                " cause=%s",
                len(held),
                ",".join(ids),
                time.monotonic() - admitted_at,
                ttl,
                "none" if cause is None else cause_summary(cause),
            )
            for lease in held:
                lease.let_expire()
        await finish_cleanup(_release_all(held), name="lease_writes.release")
