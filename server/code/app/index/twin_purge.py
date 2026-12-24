"""The ingest pass's purge of the prefix twin rows FINAL no longer serves.

Every chunk insert fans a projected copy of each row out to the twin, tombstones included,
and big parts rarely merge, so a namespace's twin keeps every copy of a key and every key
the index has dropped. The vector leg's shortlist reads all of them under FINAL to answer
the live ones. Once per `code_twin_purge_interval_seconds` per namespace, the pass counts
each configured twin's rows and live keys, and when the rows reach
`code_twin_purge_min_ratio` times the keys it purges the rows FINAL no longer serves
(`prefix_twin.purge_sql`), up to the version one interval back. A writer inserts a chunk row
within its deadline of building it, and the interval is longer than any writer's deadline,
so no row a writer is still holding is touched.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from server.core.ch import statement_timeout
from server.core.errors import caller_text
from server.core.vectors.code_tables import mapping
from server.core.vectors.prefix import parse_prefix_label
from server.settings import settings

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
    later, not on every pass. Each twin takes a count, a copy and a delete, which end by the
    stop of the pass budget (`budget`), or by `code_compaction_timeout_s` without one: a
    statement cut there is a pass error, and a budget already spent leaves the purge to a
    later pass. `head` is the steady-state steps' argument."""
    interval = settings.code_twin_purge_interval_seconds
    labels = [label for label in mapping() if parse_prefix_label(label) is not None]
    if interval <= 0 or not labels:
        return
    try:
        last = await repo.get_state_or_none(cfg.org, cfg.namespace, STATE_KEY)
        now = time.time()
        if last and now - float(last) < interval:
            return
        # The copy rewrites every live row of the namespace's twin, which can take longer
        # than a write's deadline, and a cut insert runs on in ClickHouse: the bound keeps
        # it inside the pass that erasure waits for.
        seconds = settings.code_compaction_timeout_s
        if budget is not None:
            seconds = min(seconds, budget.stop_after - time.monotonic())
        if seconds <= 0:
            return
        await repo.set_state(cfg.org, cfg.namespace, STATE_KEY, str(int(now)))
        cutoff = int((now - interval) * 1e9)
        ratio = settings.code_twin_purge_min_ratio
        with statement_timeout(seconds):
            for label in labels:
                counted = await repo.purge_twin(cfg.org, cfg.namespace, label, cutoff, ratio)
                if counted is not None:
                    logger.info(
                        "code_ingest: purged twin %s of %s: %d rows over %d live keys",
                        label,
                        cfg.label,
                        *counted,
                    )
    except Exception as e:  # the next purge drops what a failed one copied
        result.errors.append(f"{cfg.label}: {STATE_KEY}: {caller_text(e)}")
        logger.exception("code_ingest: twin purge failed for %s", cfg.label)
