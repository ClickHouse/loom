"""The reads of live legs' audit rows: their outcomes over the last day, the last
breaker transition of each process, and each registration's figures over a window that
mode advice reads."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.core.ch import get_client, query_tag

# not a setting: a memory bound on one org's registrations
_ROWS_MAX = 100_000

_OUTCOMES = """
SELECT namespace,
       JSONExtractString(subject, 'source_id') AS source_id,
       any(JSONExtractString(subject, 'source_name')) AS source_name,
       any(JSONExtractString(subject, 'engine')) AS engine,
       if(JSONExtractString(subject, 'reason') = '',
          JSONExtractString(subject, 'state'),
          concat(JSONExtractString(subject, 'state'), ':',
                 JSONExtractString(subject, 'reason'))) AS outcome,
       count() AS n
FROM loom.audit_log
WHERE org = {{org:String}}{scope}
  AND event_type = 'live.leg'
  AND ts >= now64(3) - INTERVAL 1 DAY
  AND JSONExtractString(subject, 'source_id') != ''
  AND NOT JSONExtractBool(subject, 'private')
GROUP BY namespace, source_id, outcome
LIMIT {{limit:UInt32}}
"""

_HEADS = """
SELECT namespace,
       JSONExtractString(subject, 'source_id') AS source_id,
       argMax(JSONExtractString(subject, 'source_name'), ts) AS source_name,
       argMax(JSONExtractString(subject, 'engine'), ts) AS engine,
       instance,
       argMax(JSONExtractString(subject, 'to'), ts) AS state,
       max(ts) AS at
FROM loom.audit_log
WHERE org = {{org:String}}{scope}
  AND event_type = 'live.breaker'
  AND ts >= now64(3) - INTERVAL 7 DAY
GROUP BY namespace, source_id, instance
LIMIT {{limit:UInt32}}
"""


def _statement(template: str, namespaces: list[str] | None) -> str:
    scope = "\n  AND namespace IN {namespaces:Array(String)}" if namespaces is not None else ""
    return template.format(scope=scope)


def _params(org: str, namespaces: list[str] | None) -> dict[str, Any]:
    params: dict[str, Any] = {"org": org, "limit": _ROWS_MAX}
    if namespaces is not None:
        params["namespaces"] = namespaces
    return params


async def outcomes_24h(org: str, namespaces: list[str] | None) -> list[dict[str, Any]]:
    """Live legs per (namespace, registration, outcome) over the last day; `outcome` is
    `<state>` or `<state>:<reason>`. `namespaces` None reads every namespace of `org`. A
    row that names no registration, a leg on another org's, and a private leg's row,
    which holds no outcome, are left out."""
    with query_tag("live.leg_states"):
        rows = await get_client().query_all(
            _statement(_OUTCOMES, namespaces), params=_params(org, namespaces)
        )
    return [dict(r) for r in rows]


async def breaker_heads(org: str, namespaces: list[str] | None) -> list[dict[str, Any]]:
    """Each process's last breaker transition per (namespace, registration) over the
    last week: `state` is the state it moved to, `at` when."""
    with query_tag("live.leg_states"):
        rows = await get_client().query_all(
            _statement(_HEADS, namespaces), params=_params(org, namespaces)
        )
    return [dict(r) for r in rows]


# A leg's share of the deadline is 1 when it was cut off at it, whatever its own deadline
# was. A call is its operation's digest and its parameters' digest; it repeats when the
# same call ran earlier in the same bucket of its registration's permission lag, `lags`
# holding the lag of each of `ids` at the same place.
LEG_SIGNALS_SQL = """
SELECT source_id,
       count() AS calls,
       quantileTDigest(0.95)(if(state = 'cut_off' AND reason = 'deadline', 1.0,
                                elapsed_ms / {deadline_ms:UInt32})) AS p95_share,
       countIf(state = 'rate_limited') / calls AS rate_limited_share,
       countIf(state = 'skipped' AND reason = 'identity') AS identity_skips,
       1 - uniqExact(call_id, intDiv(toUnixTimestamp(ts), lag_s)) / calls AS repeat_share
FROM (
    SELECT ts,
           JSONExtractString(subject, 'source_id') AS source_id,
           JSONExtractString(subject, 'state') AS state,
           JSONExtractString(subject, 'reason') AS reason,
           JSONExtractUInt(subject, 'elapsed_ms') AS elapsed_ms,
           concat(JSONExtractString(subject, 'digest'), ':',
                  JSONExtractString(subject, 'params_digest')) AS call_id,
           arrayElement({lags:Array(UInt32)}, indexOf({ids:Array(String)}, source_id)) AS lag_s
    FROM loom.audit_log
    WHERE org = {org:String} AND namespace = {ns:String}
      AND event_type = 'live.leg'
      AND ts >= now64(3) - toIntervalDay({days:UInt16})
      AND NOT JSONExtractBool(subject, 'private')
      AND has({ids:Array(String)}, source_id)
)
GROUP BY source_id
LIMIT {limit:UInt32}
"""


async def leg_signals(
    org: str, namespace: str, *, days: int, lags: Mapping[str, int], deadline_ms: int
) -> list[dict[str, Any]]:
    """Per registration of `lags` ({source id: permission lag bound in seconds}), its live
    legs in `namespace` over the last `days`: `calls`, the p95 of a leg's time over
    `deadline_ms` (`p95_share`), `rate_limited_share`, `identity_skips` and the share of
    calls that repeat within the lag (`repeat_share`); a registration with no leg is
    absent. A private leg's row, which holds no outcome or time, is left out. The read
    uses the audit log's sort key `(org, namespace, event_type, ts)`; the caller's query
    tag names it."""
    if not lags:
        return []
    ids = sorted(lags)
    rows = await get_client().query_all(
        LEG_SIGNALS_SQL,
        params={
            "org": org,
            "ns": namespace,
            "days": days,
            "ids": ids,
            "lags": [max(1, int(lags[i])) for i in ids],
            "deadline_ms": max(1, deadline_ms),
            "limit": len(ids),
        },
    )
    return [dict(r) for r in rows]
