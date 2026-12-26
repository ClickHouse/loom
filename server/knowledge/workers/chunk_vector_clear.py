"""The clear pass: empties the vectors `loom.chunks` still holds for the namespaces whose
vector is in `loom.chunk_ivf` (`vector_copy.drops_vector`), one partition a pass.

A chunk write stores no vector in `loom.chunks` for such a namespace once every live
replica runs `VECTORS_IN_COPY_MIGRATION` (`chunk_writes.vectors_dropped`); the rows
written before keep theirs until this pass empties them. One pass:

1. Returns while a live replica of any deployment runs an older build: that build reads
   the chunks' vectors.
2. Returns while `loom.chunks.embedding` is coded: a coded column refuses an empty
   array, and its vectors leave when the table is rebuilt plain
   (`scripts/ops/vector_codec_rebuild.py --plain`). Logged once a process.
3. Returns while the table has an unfinished mutation: an erasure's delete, a purge's or
   the last clear. An erasure's delete, which queues, waits behind at most one
   partition's clear.
4. Returns until `yield_seconds()` have passed since this process first found the table
   free of mutations after its start or its last clear. The document purge, the
   retired-version purge and the source governance worker's revocation purge stop at an
   unfinished mutation of the table and run again a whole interval later (`YIELDS_TO`),
   so a purge whose pass met a clear runs its next one before the next clear. Another
   writer's mutation seen in the gap does not start it again, so a busy purge or erasure
   does not hold the clear back; a purge whose pass met that mutation may meet the next
   clear too.
5. Sends the mutation of the oldest partition that still holds such a vector, not waited
   for, and returns.

A statement ClickHouse cannot answer now (`retry_may_pass`) is sent again every
`RETRY_SECONDS` within half the pass deadline: each is safe to send twice, since the
reads change nothing and the mutation empties only the vectors left. The data is the
cursor: a pass after a crash, or two at once, finds what is left. A pass that finds
nothing left reads the table again an hour later, in this process. An access mirror's
and a derived shadow's chunks keep their vectors.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Final

from server.auth import machines
from server.core.ch import get_client
from server.core.ch_errors import retry_may_pass
from server.core.error_summary import error_summary
from server.knowledge.domain.vector_copy import VECTORS_IN_COPY_MIGRATION
from server.knowledge.store import chunk_vector_clear
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "chunk_vector_clear"
# The pass deadline: four short reads and a mutation that is not waited for.
# not a setting: sized to those statements, not to the interval
MAX_PASS_SECONDS: Final = 60.0
# How long a process reads no partition after a pass found none left to clear: a chunk
# write stores no such vector once the fleet runs the migration, so one appears only
# where an embedding rebuild publishes its new vectors, or a replica rolled back writes.
# not a setting: those are rare
QUIET_SECONDS: Final = 3600.0
# The workers whose purge stops while a mutation of loom.chunks is unfinished and waits
# their whole interval before the next pass.
YIELDS_TO: Final = (
    "knowledge_document_purge",
    "knowledge_retired_purge",
    "knowledge_source_governance",
)
# How long a pass waits before it sends again a statement ClickHouse could not answer.
# not a setting: a fraction of the pass deadline, which bounds the retries
RETRY_SECONDS: Final = 5.0

_quiet_until = 0.0
_coded_logged = False
# When this process first found the table free of mutations after its start or its last
# clear (`time.monotonic()`); None until then.
_free_since: float | None = None


def reset() -> None:
    """Forget the quiet period, the logged coded column and the free table (tests)."""
    global _quiet_until, _coded_logged, _free_since
    _quiet_until = 0.0
    _coded_logged = False
    _free_since = None


def yield_seconds() -> float:
    """The gap between a clear found finished and the next one: the longest interval of
    the workers it yields to (`YIELDS_TO`)."""
    from server.workers.registry import worker_spec

    return max(float(worker_spec(name).interval_seconds) for name in YIELDS_TO)


async def run_pass() -> dict[str, Any]:
    with record_pass(WORKER) as rec:
        rec.outcome = await _pass()
        return rec.outcome


async def _pass() -> dict[str, Any]:
    global _quiet_until, _coded_logged, _free_since
    if time.monotonic() < _quiet_until:
        return {"idle": "quiet"}
    if not await machines.fleet_at(get_client(), VECTORS_IN_COPY_MIGRATION):
        return {"idle": "fleet"}
    until = time.monotonic() + MAX_PASS_SECONDS / 2
    if not await _answered(chunk_vector_clear.plain_column, until):
        if not _coded_logged:
            log.info(
                "chunks.embedding is coded: its vectors leave with vector_codec_rebuild --plain"
            )
            _coded_logged = True
        return {"idle": "coded"}
    if await _answered(chunk_vector_clear.other_mutations, until):
        return {"idle": "mutations"}
    if _free_since is None:
        _free_since = time.monotonic()
    if time.monotonic() - _free_since < yield_seconds():
        return {"idle": "yielding"}
    pending = await _answered(chunk_vector_clear.pending_partitions, until)
    if not pending:
        _quiet_until = time.monotonic() + QUIET_SECONDS
        return {"idle": "done"}
    partition, rows = pending[0]
    await _answered(lambda: chunk_vector_clear.clear(partition), until)
    _free_since = None
    log.info("chunk_vector_clear: clearing %d vectors of partition %s", rows, partition)
    return {"partition": partition, "rows": rows, "partitions_left": len(pending)}


async def _answered[T](send: Callable[[], Awaitable[T]], until: float) -> T:
    """`send()`, sent again every `RETRY_SECONDS` while ClickHouse cannot answer it now
    (`retry_may_pass`) and a retry starts before `until` (monotonic); then its error is
    raised."""
    while True:
        try:
            return await send()
        except Exception as e:
            if not retry_may_pass(e) or time.monotonic() + RETRY_SECONDS > until:
                raise
            log.info("chunk_vector_clear: ClickHouse did not answer, again: %s", error_summary(e))
        pass_context.check_stop()
        await asyncio.sleep(RETRY_SECONDS)
