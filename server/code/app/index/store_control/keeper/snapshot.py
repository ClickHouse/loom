"""The registry snapshot of the stores, and the key revisions this process reports reading.

The keys are read into the process's snapshot (`stores.set_store_rows`) one read at a time, and
the revision of each key it read is reported (`code_store_reads/` keys of loom.control_state)
once the member flags are read too. That report is the fleet's acknowledgement of a membership
switch: a cleanup that drops rows only the old mapping reads waits for every live process to
report the switch's revision of its key (`fence`, `fleet`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import weakref
from collections.abc import AsyncIterator, Mapping
from contextvars import ContextVar
from typing import Any

from server.code.domain.index import stores

logger = logging.getLogger("loom.code_index.repo_registry")

# The reads of the registry run one at a time. A read that began before a switch can return
# after one that began after it; installed last it would put the earlier mapping back, and
# report its revision after the newer one was acknowledged, while an unpin drops the own rows
# a process that maps the member the old way still reads.
_READ_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


# The task holding the lock, not a flag: a task created inside a read copies the context, so
# a flag would pass it through as the holder's own read.
_READING: ContextVar[asyncio.Task[Any] | None] = ContextVar("loom_registry_reading", default=None)


@contextlib.asynccontextmanager
async def one_read_at_a_time() -> AsyncIterator[None]:
    """Hold the registry's read lock; a read made inside one that already holds it (the
    stores read of a full refresh) takes no second; a task it started does."""
    me = asyncio.current_task()
    if me is not None and _READING.get() is me:
        yield
        return
    loop = asyncio.get_running_loop()
    lock = _READ_LOCKS.get(loop)
    if lock is None:
        lock = _READ_LOCKS[loop] = asyncio.Lock()
    async with lock:
        token = _READING.set(me)
        try:
            yield
        finally:
            _READING.reset(token)


async def read_stores(ch: Any | None = None) -> bool:
    """Read every key into the stores snapshot now. False when the read failed and the
    last snapshot was kept; until a first read `stores.store_of` refuses."""
    async with one_read_at_a_time():
        try:
            from server.code.app.index.store_control.keeper.registry import registry_rows
            from server.code.store.index import CodeRepo

            stores.set_store_rows(await registry_rows(CodeRepo(ch)))
        except Exception as e:  # noqa: BLE001 — keep the last snapshot; store_of refuses until read
            logger.warning("code_stores: refresh failed, keeping the last snapshot: %s", e)
            return False
        return True


async def report_registry_reads(ch: Any | None, reads: Mapping[str, int]) -> None:
    """Report the key revisions this process maps members by, once it maps every flag by
    them too, when they differ from the ones this process last reported. A cleanup of a
    membership switch (`pin`, `move`) waits for every live process to report the revision of
    its switch, and a process still holding the old `store_member` flag reads the rows the
    cleanup drops. A failed report leaves the older one standing, which only holds the
    cleanup back, and is retried next read."""
    global _REPORTED
    from server.code.store.index import CodeRepo
    from server.core import instances

    repo = CodeRepo(ch)
    key = (instances.instance_id(), tuple(sorted((k, int(v)) for k, v in reads.items())))
    if key == _REPORTED:
        return
    try:
        await repo.report_store_reads(key[0], dict(key[1]))
    except Exception as e:  # noqa: BLE001 — the snapshot is read; the report is retried next read
        logger.warning("code_stores: key revisions not reported: %s", e)
        return
    _REPORTED = key


# (instance id, key revisions) this process last reported.
_REPORTED: tuple[str, tuple[tuple[str, int], ...]] | None = None


def reset_for_tests() -> None:
    """This process has reported no revisions."""
    global _REPORTED
    _REPORTED = None
