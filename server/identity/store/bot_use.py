"""What each bot of an org did over the last day, as the bots listing shows it: its
requests and their upstream cost on the ordinary ledger (`loom.agent_events`), whose
`bot` column names the bot behind every token shape of its calls. Only the rows of the
namespaces the reader's view reaches are read into a sum."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, Final

from server.core.ch import set_query_tag
from server.core.logging_config import log_value
from server.core.principals import COLLECTION_PREFIX
from server.core.repo_base import _CHClient, _default_client

log = logging.getLogger(__name__)

WINDOW_S: Final = 86_400  # not a setting: the "last 24 hours" the listing names

# The cut is in the statement, before the sums: no row of a namespace the reader cannot
# see is read into one. One row a bot, so the LIMIT cuts nothing.
_USE_SQL = """
SELECT bot, count() AS requests, toFloat64(sum(upstream_cost_usd)) AS cost_usd
FROM loom.agent_events
WHERE org = {{org:String}} AND bot IN {{bots:Array(String)}}
  AND ts >= now64(3) - toIntervalSecond({{window_s:UInt32}})
  AND NOT has({{use_hidden:Array(String)}}, namespace){collections}
GROUP BY bot
LIMIT {{n:UInt32}}
"""
# The collections the reader cannot read, left out by prefix.
_COLLECTIONS = (
    "\n  AND (NOT startsWith(namespace, {col_prefix:String})"
    " OR namespace IN {col_readable:Array(String)})"
)


async def use_in_view(
    org: str,
    bots: Sequence[str],
    *,
    hidden: Sequence[str],
    readable: Sequence[str] | None,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]] | None:
    """{bot: {"requests", "cost_usd"}} of `bots` in `org` over the last WINDOW_S seconds,
    counting no row of a namespace in `hidden` nor of a collection outside `readable`
    (None: every collection). A bot with no row is absent. None when the ledger cannot be
    read, which is logged: the listing answers without the figures. No bot reads
    nothing."""
    if not bots:
        return {}
    params: dict[str, Any] = {
        "org": org,
        "bots": list(bots),
        "window_s": WINDOW_S,
        "use_hidden": sorted(hidden),
        "n": len(bots),
    }
    collections = ""
    if readable is not None:
        collections = _COLLECTIONS
        params |= {"col_prefix": COLLECTION_PREFIX, "col_readable": sorted(readable)}
    set_query_tag("admin.bots_use")
    try:
        rows = await (ch or _default_client()).query_all(
            _USE_SQL.format(collections=collections), params=params
        )
    except Exception as e:  # noqa: BLE001 — an unread use leaves the bots listed
        log.warning(
            "bots.list: the use of %s's bots was not read (%s)", log_value(org), type(e).__name__
        )
        return None
    return {
        str(r["bot"]): {"requests": int(r["requests"]), "cost_usd": float(r["cost_usd"])}
        for r in rows
    }
