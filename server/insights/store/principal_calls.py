"""The ops one bot called in an org over the last days, from the call ledger: what
`loom contracts report` judges against a deployment's consumer census
(`server.operations.consumer_census`)."""

from __future__ import annotations

from datetime import datetime
from typing import Final

from server.core.ch import CHClient
from server.core.datetimes import as_aware_utc
from server.core.principals import SERVICE_ACCOUNT

# not a setting: well past the ops and the few other names a transport files a request
# under; a ledger naming more is refused rather than judged in part
MAX_OPERATIONS: Final = 2000

# One stream's request rows of the bot: by the `bot` column, or, on a row a build wrote
# before it recorded one, by the subject the call came from or acted for (`sa:<bot>`, or
# `sa:<bot>:<agent>` for an agent of its CI trust). `org` leads both tables' key.
_STREAM_SQL = """
SELECT operation, ts
FROM {table}
WHERE org = {{org:String}}
  AND ts >= now64(3) - toIntervalDay({{days:UInt16}})
  AND kind = 'request'
  AND (bot = {{bot:String}}
       OR subject = {{subject:String}} OR startsWith(subject, {{agents:String}})
       OR impersonated_by = {{subject:String}} OR startsWith(impersonated_by, {{agents:String}}))
"""
# Both streams: a call that read a mirror is kept in `loom.agent_events_private` only.
PRINCIPAL_CALLS_SQL = f"""
SELECT operation, count() AS calls, min(ts) AS first_ts, max(ts) AS last_ts
FROM (
{_STREAM_SQL.format(table="loom.agent_events")}
UNION ALL
{_STREAM_SQL.format(table="loom.agent_events_private")}
)
GROUP BY operation
ORDER BY operation
LIMIT {MAX_OPERATIONS + 1}
"""


async def principal_op_calls(
    ch: CHClient, *, org: str, bot: str, days: int
) -> list[tuple[str, int, datetime, datetime]]:
    """Each op `bot` called in `org` over the last `days` days, by name: its calls and the
    first and last of them (aware UTC). Raises what the read raises, and ValueError past
    MAX_OPERATIONS names, so no report is judged from part of the ledger."""
    subject = f"{SERVICE_ACCOUNT}{bot}"
    rows = await ch.query_all(
        PRINCIPAL_CALLS_SQL,
        {"org": org, "days": days, "bot": bot, "subject": subject, "agents": f"{subject}:"},
    )
    if len(rows) > MAX_OPERATIONS:
        raise ValueError(f"the ledger names more than {MAX_OPERATIONS} operations for {bot}")
    return [
        (
            str(r["operation"]),
            int(r["calls"]),
            as_aware_utc(r["first_ts"]),
            as_aware_utc(r["last_ts"]),
        )
        for r in rows
    ]
