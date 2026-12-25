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
3. Returns while the table has an unfinished mutation: an erasure's delete or the last
   clear. A clear never queues more than one partition ahead of an erasure.
4. Sends the mutation of the oldest partition that still holds such a vector, not waited
   for, and returns.

The data is the cursor: a pass after a crash, or two at once, finds what is left. A pass
that finds nothing left reads the table again an hour later, in this process. An access
mirror's and a derived shadow's chunks keep their vectors.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Final

from server.auth import machines
from server.core.ch import get_client
from server.knowledge.domain.vector_copy import VECTORS_IN_COPY_MIGRATION
from server.knowledge.store import chunk_vector_clear
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "chunk_vector_clear"
# The pass deadline: four short reads and a mutation that is not waited for.
MAX_PASS_SECONDS: Final = 60.0
# How long a process reads no partition after a pass found none left to clear: a chunk
# write stores no such vector once the fleet runs the migration, so one appears only
# where an embedding rebuild publishes its new vectors, or a replica rolled back writes.
QUIET_SECONDS: Final = 3600.0

_quiet_until = 0.0
_coded_logged = False


def reset() -> None:
    """Forget the quiet period and the logged coded column (tests)."""
    global _quiet_until, _coded_logged
    _quiet_until = 0.0
    _coded_logged = False


async def run_pass() -> dict[str, Any]:
    with record_pass(WORKER) as rec:
        rec.outcome = await _pass()
        return rec.outcome


async def _pass() -> dict[str, Any]:
    global _quiet_until, _coded_logged
    if time.monotonic() < _quiet_until:
        return {"idle": "quiet"}
    if not await machines.fleet_at(get_client(), VECTORS_IN_COPY_MIGRATION):
        return {"idle": "fleet"}
    if not await chunk_vector_clear.plain_column():
        if not _coded_logged:
            log.info(
                "chunks.embedding is coded: its vectors leave with vector_codec_rebuild --plain"
            )
            _coded_logged = True
        return {"idle": "coded"}
    if await chunk_vector_clear.other_mutations():
        return {"idle": "mutations"}
    pending = await chunk_vector_clear.pending_partitions()
    if not pending:
        _quiet_until = time.monotonic() + QUIET_SECONDS
        return {"idle": "done"}
    partition, rows = pending[0]
    await chunk_vector_clear.clear(partition)
    log.info("chunk_vector_clear: clearing %d vectors of partition %s", rows, partition)
    return {"partition": partition, "rows": rows, "partitions_left": len(pending)}
