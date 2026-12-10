"""Writes an entry's `tier_lags` row (`server.code.domain.index.tier_lags`) after the
ingest pass fetched it, on the host that holds the mirror.

Each watermark is counted against the tip just fetched, once per (mark, tip) pair: a pair
the row already holds runs no git, and the row is written only when the tip or a mark
moved. Never fails the pass.
"""

from __future__ import annotations

import logging
from typing import Any

from server.code.domain.index import tier_lags

logger = logging.getLogger("loom.workers.code_ingest")

# What the ingest pass reads for an entry after its fetch: the watermarks and the row.
STATE_KEYS: list[str] = [*tier_lags.WATERMARK_KEYS, tier_lags.KEY]


async def publish(repo: Any, cfg: Any, tip: str, marks: dict[str, str]) -> None:
    """Count each watermark in `marks` (the entry's `STATE_KEYS` rows) against `tip`
    and write the row when it changed."""
    from server.code.app.index import gitrepo
    from server.code.app.index_status import _lag_between

    try:
        prev = tier_lags.parse(marks.get(tier_lags.KEY, ""))
        kept = prev.lags if prev is not None and prev.tip == tip else {}
        lags: dict[str, tuple[str, int]] = {}
        for key in tier_lags.WATERMARK_KEYS:
            mark = marks.get(key, "")
            if not mark:
                continue
            if key in kept and kept[key][0] == mark and kept[key][1] >= 0:
                lags[key] = kept[key]
            else:
                lags[key] = (mark, await _lag_between(gitrepo, cfg.git_dir, mark, tip))
        row = tier_lags.TierLags(tip, lags)
        if prev == row:
            return
        await repo.set_state(cfg.org, cfg.namespace, tier_lags.KEY, row.to_json())
    except Exception as e:  # noqa: BLE001 — the lags are a gauge's input, never the pass's
        logger.debug("code_ingest: tier_lags not published for %s: %s", cfg.namespace, e)
