"""An import checks the ledger under a lease. A registered erasure drains earlier writes."""

from __future__ import annotations

import asyncio
import logging
import math
import time
import zlib
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from typing import Any

from server.core import leases, pg, rmt_carry
from server.settings import settings

log = logging.getLogger(__name__)
# A session delete can hold a message lock that an importer needs in 30 seconds.
# not a setting: the wait stays under those 30 seconds and inside the saga's deadline.
_WAIT_S = 10
# A renewing lease has its own thread and client. Keep the assignment stable
# across builds so an erasure always checks the same key as the writer.
_STRIPES = 32


class ImportBusy(Exception):
    """A receiving org is still held by another import or a previous attempt."""


def _lease_client(ch: Any) -> Any:
    return ch


def _name(org: str) -> str:
    return f"instance.import:{zlib.crc32(org.encode()) % _STRIPES}"


def shared() -> bool:
    return settings.storage == "clickhouse" and not pg.enabled()


@asynccontextmanager
async def writing(ch: Any, orgs: Collection[str]) -> AsyncIterator[None]:
    """Take all receiving orgs before the final ledger read and the first write."""
    if not orgs or not shared():
        yield
        return
    names = sorted({_name(org) for org in orgs})
    # Even the last send before a crash must finish before Keeper releases the org.
    ttl = math.ceil(2 * rmt_carry.send_bound_s())
    acquired = False
    try:
        async with leases.cluster_leases(names, ttl_s=ttl, ch=_lease_client(ch)) as held:
            acquired = True

            def send_by() -> float:
                return min(lease.renewed_at for lease in held) + ttl - rmt_carry.send_bound_s()

            with rmt_carry.claim_writes(send_by, keep_resent=True) as pending:
                yield
                if pending:
                    for lease in held:
                        lease.let_expire()
    except leases.LeaseBusy as e:
        if acquired:
            raise
        raise ImportBusy from e


async def drained(org: str) -> bool:
    """The request is already visible. Later imports must refuse it under their lease.
    Wait inside the saga deadline so recovery takes over if this call runs out of time."""
    if not shared():
        return True
    deadline = time.monotonic() + _WAIT_S
    while True:
        try:
            held = await leases.has_live_holder(_name(org), ch=_lease_client(None))
        except Exception as e:  # noqa: BLE001 — recovery must retry an unreadable lease
            log.warning("erasure could not check the import lease (%s)", type(e).__name__)
            return False
        if not held:
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.5)
