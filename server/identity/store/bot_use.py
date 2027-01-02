"""What each bot of an org did over the last day, as the bots listing shows it: its
requests and their upstream cost on the ordinary ledger (`loom.agent_events`), whose
`bot` column names the bot behind every token shape of its calls. Only the rows of the
namespaces the reader's view reaches are read into a sum, and of those, a call filed
through a row not every reader of its namespace reads only when the request is served
that row's labels."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, Final

from server.core import ch_params
from server.core.ch import set_query_tag
from server.core.event_source import served_sql
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient, _default_client
from server.observability.store.event_reads import served_labels

log = logging.getLogger(__name__)

WINDOW_S: Final = 86_400  # not a setting: the "last 24 hours" the listing names

# The cut is in the statement, before the sums: no row of a namespace the reader cannot
# see, nor one whose labels the request is not served, is read into one. A call's verdict
# row (`memory.ask`'s deferred judge) adds its cost but is no request. One row a bot, so
# the LIMIT cuts nothing.
_WHERE = (
    "org = {{org:String}} AND bot IN {{bots:Array(String)}}"
    " AND ts >= now64(3) - toIntervalSecond({{window_s:UInt32}}) AND {not_hidden}{scope}"
)
_USE_SQL = """
SELECT bot, countIf(kind = 'request') AS requests, toFloat64(sum(upstream_cost_usd)) AS cost_usd
FROM loom.agent_events
WHERE {where} AND {served}
GROUP BY bot
LIMIT {{n:UInt32}}
"""


async def use_in_view(
    org: str,
    bots: Sequence[str],
    *,
    hidden: Sequence[str],
    scope: str,
    scope_params: dict[str, Any],
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]] | None:
    """{bot: {"requests", "cost_usd"}} of `bots` in `org` over the last WINDOW_S seconds,
    counting no row of a namespace in `hidden` nor of a collection `scope` leaves out
    (`collection_clause`'s fragment and its `scope_params`; "" for every collection), nor
    one whose labels the request is not served (`event_reads.served_labels`). A bot with
    no row is absent. None when the ledger cannot be read, which is logged: the
    listing answers without the figures. No bot reads nothing."""
    if not bots:
        return {}
    not_hidden, bound = ch_params.none_of("namespace", hidden, "use_hidden")
    where = _WHERE.format(not_hidden=not_hidden, scope=scope)
    params = {**scope_params, "org": org, "bots": list(bots), "window_s": WINDOW_S, **bound}
    ch = ch or _default_client()
    set_query_tag("admin.bots_use")
    try:
        params.update(await served_labels(org, where, params, ch=ch))
        rows = await ch.query_all(
            _USE_SQL.format(where=where, served=served_sql()), params={**params, "n": len(bots)}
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
