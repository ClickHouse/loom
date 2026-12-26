"""The ops each of an org's bots called over the last days, from the call ledger: what
`loom contracts report` judges against a deployment's consumer census
(`server.operations.consumer_census`)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Final, NamedTuple

from server.core.ch import CHClient
from server.core.datetimes import as_aware_utc

# not a setting: well past the ops and the few other names a transport files a request
# under; a ledger naming more for a bot is refused rather than judged in part
MAX_OPERATIONS: Final = 2000

# The bot behind a request row, as the transport names it (`server.auth.agents.bot_of`):
# the `bot` column, or, on a row a build wrote before it recorded one, the bot of the
# subject the call came from or acted for (`sa:<bot>`, or `sa:<bot>:<agent>` for an agent
# of its CI trust).
_CALLER = """multiIf(
    bot != '', bot,
    startsWith(subject, 'sa:'), splitByChar(':', subject)[2],
    startsWith(impersonated_by, 'sa:'), splitByChar(':', impersonated_by)[2],
    '')"""
# One stream's request rows of the bots asked. `org` leads both tables' key.
_STREAM_SQL = """
SELECT {caller} AS caller, operation, ts
FROM {table}
WHERE org = {{org:String}}
  AND ts >= now64(3) - toIntervalDay({{days:UInt16}})
  AND kind = 'request'
  AND caller IN {{bots:Array(String)}}
"""
# Both streams, read once for every bot of the org: a call that read a mirror is kept in
# `loom.agent_events_private` only.
PRINCIPAL_CALLS_SQL = f"""
SELECT caller, operation, count() AS calls, min(ts) AS first_ts, max(ts) AS last_ts
FROM (
{_STREAM_SQL.format(caller=_CALLER, table="loom.agent_events")}
UNION ALL
{_STREAM_SQL.format(caller=_CALLER, table="loom.agent_events_private")}
)
GROUP BY caller, operation
ORDER BY caller, operation
LIMIT {MAX_OPERATIONS + 1} BY caller
"""


class OpCallsRow(NamedTuple):
    """A bot's calls of one op: how many, and the first and last of them (aware UTC)."""

    op: str
    calls: int
    first_ts: datetime
    last_ts: datetime


async def op_calls_by_bot(
    ch: CHClient, *, org: str, bots: Sequence[str], days: int
) -> dict[str, list[OpCallsRow]]:
    """Each op each of `bots` called in `org` over the last `days` days, by bot and then by
    name, from one read of the org's ledger; a bot with no call is absent. Raises what the
    read raises, and ValueError past MAX_OPERATIONS names for a bot, so no report is judged
    from part of the ledger."""
    rows = await ch.query_all(PRINCIPAL_CALLS_SQL, {"org": org, "days": days, "bots": list(bots)})
    called: dict[str, list[OpCallsRow]] = {}
    for r in rows:
        bot = str(r["caller"])
        ops = called.setdefault(bot, [])
        if len(ops) == MAX_OPERATIONS:
            raise ValueError(f"the ledger names more than {MAX_OPERATIONS} operations for {bot}")
        ops.append(
            OpCallsRow(
                op=str(r["operation"]),
                calls=int(r["calls"]),
                first_ts=as_aware_utc(r["first_ts"]),
                last_ts=as_aware_utc(r["last_ts"]),
            )
        )
    return called
