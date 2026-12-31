"""The ingest pass's purge of the prefix twin rows FINAL no longer serves.

Every chunk insert fans a projected copy of each row out to the twin, tombstones included,
and big parts rarely merge, so a namespace's twin keeps every copy of a key and every key
the index has dropped, which the vector leg's shortlist reads under FINAL. Once per
`code_twin_purge_interval_seconds` per namespace, when the twin's rows reach
`code_twin_purge_min_ratio` times its live keys, the pass purges the rows up to the version
one interval back (`prefix_twin.purge_sql`), which no writer still holds
(`CodeSettings._check_twin_purge_interval`).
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
    Unix seconds), so a failed purge is a pass error tried again an interval later. Only a
    supervised pass purges: its statements end halfway through the tail the pass budget
    leaves before the pass's deadline, which erasure waits for, each bound as
    `prefix_twin._until` gives it, and the rest of the tail is the pass's. `head` is the
    steady-state steps' argument."""
    interval = settings.code_twin_purge_interval_seconds
    labels = [label for label in mapping() if is_prefix_twin(label)]
    # The copy rewrites every live row of the namespace's twin, and a cut insert runs on in
    # ClickHouse: only the pass deadline, which erasure waits for, bounds it safely.
    left = pass_context.time_left()
    if interval <= 0 or not labels or budget is None or not 0 < left < math.inf:
        return
    deadline = time.monotonic() + left
    stop_at = min(deadline, (budget.stop_after + deadline) / 2)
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
        # A purge that finishes drops what a failed one copied.
        result.errors.append(f"{cfg.label}: {STATE_KEY}: {caller_text(e)}")
        logger.exception("code_ingest: twin purge failed for %s", cfg.label)
