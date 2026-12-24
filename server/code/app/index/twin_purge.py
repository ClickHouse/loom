"""The ingest pass's purge of the prefix twin rows FINAL no longer serves.

Every chunk insert fans a projected copy of each row out to the twin, tombstones included,
and big parts rarely merge, so a namespace's twin keeps every copy of a key and every key
the index has dropped. The vector leg's shortlist reads all of them under FINAL to answer
the live ones. Once per `code_twin_purge_interval_seconds` per namespace, the pass counts
each configured twin's rows and live keys, and when the rows reach
`code_twin_purge_min_ratio` times the keys it purges the rows FINAL no longer serves
(`prefix_twin.purge_sql`), up to the version one interval back. A writer stamps a chunk
row's version when it builds the row and inserts it within its pass's deadline, or, outside
a supervised pass, at most one file's embed call later; the interval is longer than either
(`CodeSettings._check_twin_purge_interval`), so no row a writer is still holding is touched.
"""

from __future__ import annotations

import logging
import math
import time
from typing import TYPE_CHECKING, Any

from server.code.store.index.prefix_twin import is_prefix_twin
from server.core.errors import caller_text
from server.core.vectors.code_tables import mapping
from server.settings import settings
from server.workers import pass_context

if TYPE_CHECKING:
    from server.code.app.index.pass_budget import CodeIngestResult, PassBudget

logger = logging.getLogger(__name__)

STATE_KEY = "twin_purge"


async def maybe_purge(
    repo: Any,
    cfg: Any,
    head: str,
    result: CodeIngestResult,
    *,
    budget: PassBudget | None = None,
) -> None:
    """Purge each configured twin of `cfg`'s namespace that needs it when the last attempt
    is an interval old. The time is recorded first (`code_index_state` key `twin_purge`, the
    Unix seconds), so a purge that fails is a pass error and is tried again an interval
    later, not on every pass. A purge runs only in a supervised pass: like every unit of the
    walk it starts only before the pass budget's stop, which the walk checks before the
    step, and its statements end by the pass's deadline, which erasure waits for, and within
    their usual deadlines; one cut at either is a pass error. A refresh's pass has no
    deadline and purges nothing. `head` and `budget` are the steady-state steps'
    arguments."""
    interval = settings.code_twin_purge_interval_seconds
    labels = [label for label in mapping() if is_prefix_twin(label)]
    # The copy rewrites every live row of the namespace's twin, and a cut insert runs on in
    # ClickHouse: only the pass deadline, which erasure waits for, bounds it safely.
    left = pass_context.time_left()
    if interval <= 0 or not labels or not 0 < left < math.inf:
        return
    stop_at = time.monotonic() + left
    try:
        last = await repo.get_state_or_none(cfg.org, cfg.namespace, STATE_KEY)
        now = time.time()
        if last and now - float(last) < interval:
            return
        await repo.set_state(cfg.org, cfg.namespace, STATE_KEY, str(int(now)))
        cutoff = int((now - interval) * 1e9)
        ratio = settings.code_twin_purge_min_ratio
        for label in labels:
            counted = await repo.purge_twin(
                cfg.org, cfg.namespace, label, cutoff, ratio, stop_at=stop_at
            )
            if counted is not None:
                logger.info(
                    "code_ingest: purged twin %s of %s: %d rows over %d live keys",
                    label,
                    cfg.label,
                    *counted,
                )
    except Exception as e:  # the rest of the walk must run
        # The next purge drops what a failed one copied.
        result.errors.append(f"{cfg.label}: {STATE_KEY}: {caller_text(e)}")
        logger.exception("code_ingest: twin purge failed for %s", cfg.label)
