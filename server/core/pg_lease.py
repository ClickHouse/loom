"""The lease a Postgres-authority commit holds while it is published to ClickHouse.

Its publisher (for memory a publication lane, or a writer that sends rows of its own; for
knowledge the writer) sends nothing once the lease is about to end, and every insert it
sends starts within the transit allowance of that end (`rmt_carry.under_lease`): an erasure
that removed the delivery waits out the lease (`pg.wait_out`) and then finds every copy the
publisher could land. Past it, another holder publishes the committed rows, and a write
still waiting for them answers PUBLICATION_PENDING (the memory writes that answer at their
commit: docs/architecture/storage-authority.md, "Publication"). Shared by the memory and
knowledge authorities.

A publish job's rows go through `send`, from the publish loop and from a writer that sends
its own job alike.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

from server.core import ch, ch_writes, pg, rmt_carry
from server.core.ch_names import split_table
from server.core.error_summary import error_summary
from server.core.errors import LoomServerError
from server.settings import settings

log = logging.getLogger(__name__)

# The `last_error` of a delivery `loom reconcile` holds parked until the erasures it
# predates ran again (memory's and knowledge's alike).
HELD_BY_RECONCILE = "held by loom reconcile"

# Each projection's partition (`ch_writes.partition_of`), from its live partition key read
# once per process: None for a table without one, whose inserts are never split.
_partitions: dict[str, ch_writes.Partition | None] = {}


class PublicationPending(LoomServerError):
    """503: the write is committed and the delivery worker publishes its rows; it is
    not to be made again. Which ops answer it: storage-authority.md, "The write path"
    (memory) and "Knowledge documents"."""

    code = "PUBLICATION_PENDING"
    status_code = 503

    def __init__(self, **extra: Any) -> None:
        super().__init__(
            "the write is committed; do not repeat it. Its ClickHouse rows follow shortly",
            committed=True,
            retry_after_s=1,
            **extra,
        )

    @classmethod
    def after(cls, cause: BaseException, **extra: Any) -> PublicationPending:
        """The answer to a committed write whose publication failed, the cause logged;
        `extra` names what the write made (a record write's `record_id`)."""
        log.warning(
            "a committed write's publication is left to the delivery worker: %s",
            error_summary(cause),
        )
        return cls(**extra)


def lease_deadline(lease_seconds: float, started: float) -> float:
    return started + lease_seconds - settings.pg_lease_margin_seconds


def check_lease(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise PublicationPending()


def check_lease_after_durable_read(deadline: float) -> None:
    """`check_lease` after a durable read (`pg.durable_transaction`), for a lease that was
    live before it: one the read ended (its standby wait) is a Postgres outage, which a
    pass releases uncounted, not a late send counted as the delivery's attempt."""
    if time.monotonic() >= deadline:
        raise pg.PostgresUnavailableError("the durable read outlasted the lease")


@contextlib.contextmanager
def leased(deadline: float | None) -> Iterator[None]:
    """ClickHouse writes made under the lease ending at `deadline` (None: under none):
    refused once the lease is about to end, and every insert they send starts within
    the transit allowance of that end however long it waits (`rmt_carry.under_lease`),
    which an erasure waits out."""
    if deadline is None:
        yield
        return
    check_lease(deadline)
    with rmt_carry.under_lease(deadline):
        yield


async def send(pages: AsyncIterator[tuple[str, list[dict[str, Any]]]], deadline: float) -> None:
    """A publish job's pages, each into the ClickHouse projection it names, under the lease
    ending at `deadline` (`leased`)."""
    with leased(deadline):
        async for table, rows in pages:
            await insert(table, rows)


async def insert(table: str, rows: list[dict[str, Any]]) -> None:
    """One committed insert of `rows` into `table`, split into blocks of at most 100
    partitions when the live table has a partition key."""
    if not rows:
        return
    partition = await _partition(table)
    client = ch.get_client()
    for block in ch_writes.partition_blocks(rows, partition):
        await client.insert(table, block, settings=ch_writes.committed_insert_settings())


async def _partition(table: str) -> ch_writes.Partition | None:
    if table not in _partitions:
        db, name = split_table(table)
        row = await ch.get_client().query_one(
            "SELECT partition_key FROM system.tables WHERE database = {db:String} "
            "AND name = {t:String}",
            params={"db": db, "t": name},
        )
        _partitions[table] = ch_writes.partition_of(str((row or {}).get("partition_key") or ""))
    return _partitions[table]
