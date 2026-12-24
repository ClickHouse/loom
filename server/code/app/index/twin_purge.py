"""The ingest pass's purge of the prefix twin rows FINAL no longer serves.

Every chunk insert fans a projected copy of each row out to the twin, tombstones included,
and big parts rarely merge, so a namespace's twin keeps every copy of a key and every key
the index has dropped. The vector leg's shortlist reads all of them under FINAL to answer
the live ones. Once per `code_twin_purge_interval_seconds` per namespace, the pass counts
each configured twin's rows and live keys, and when the rows reach
`code_compact_min_ratio` times the keys it purges the rows FINAL no longer serves
(`prefix_twin.purge_sql`), up to the version one interval back: a pass builds its rows
well inside an interval, so no row a pass is still writing is touched.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from server.code.store.index.prefix_twin import is_prefix_twin
from server.core.vectors.code_tables import mapping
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
    """Purge each configured twin of `cfg`'s namespace that needs it when the last check
    is an interval old, and record when (`code_index_state` key `twin_purge`, the Unix
    seconds). A failed purge is a pass error and leaves the time as it was, so the next
    pass tries again. `head` and `budget` are the steady-state steps' arguments; the
    purge is two statements and takes no budget."""
    interval = settings.code_twin_purge_interval_seconds
    labels = [label for label in mapping() if is_prefix_twin(label)]
    if interval <= 0 or not labels:
        return
    try:
        last = await repo.get_state_or_none(cfg.org, cfg.namespace, STATE_KEY)
        now = time.time()
        if last and now - float(last) < interval:
            return
        cutoff = time.time_ns() - interval * 1_000_000_000
        ratio = settings.code_compact_min_ratio
        for label in labels:
            await repo.purge_twin(cfg.org, cfg.namespace, label, cutoff, ratio)
        await repo.set_state(cfg.org, cfg.namespace, STATE_KEY, str(int(now)))
    except Exception as e:  # the twin keeps its rows; the pass goes on
        result.errors.append(f"{cfg.label}: {STATE_KEY}: {type(e).__name__}: {e}")
        logger.exception("code_ingest: twin purge failed for %s", cfg.label)
