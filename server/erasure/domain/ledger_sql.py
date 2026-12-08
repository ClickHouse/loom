"""The predicates over `loom.erasure_requests` of a reader's erasure fence.

One text for every statement that reads the fence: the ledger store's own reads and a
statement of another plane that carries the fence as one of its legs. A copy per
statement drifts, and a fence that drifts fails open.
"""

from __future__ import annotations

from typing import Any

from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX

# An erasure still open for a reader that started at `since`: not completed, or completed
# after it, less the clock margin.
UNFINISHED_SINCE = """(status != 'completed'
    OR completed_at >= fromUnixTimestamp({since:Int64}) - INTERVAL {margin:UInt32} SECOND)"""

# The erasures unfinished since `since` that may reach a row of the namespace `ns`: its
# own, the user scopes of `uid` (of every user with `any_user`), and every other scope,
# which the caller parses (namespace lists). `skip_abandoned` leaves out a saga the
# recovery worker gave up on.
UNFINISHED_REACHING = f"""org = {{org:String}} AND {UNFINISHED_SINCE}
              AND NOT ({{skip_abandoned:Bool}} AND status = 'failed'
                       AND startsWith(failure_reason, {{abandoned:String}}))
              AND ((scope_type = 'namespace' AND scope_value = {{ns:String}})
                   OR (scope_type = 'user_id'
                       AND ({{any_user:Bool}} OR scope_value = {{uid:String}}))
                   OR scope_type NOT IN ('namespace', 'user_id'))"""


def unfinished_reaching_params(
    org: str,
    namespace: str,
    user_id: str | None,
    since_s: int,
    margin_s: int,
    *,
    skip_abandoned: bool = False,
) -> dict[str, Any]:
    """What `UNFINISHED_REACHING` binds; `user_id` None reads every user's erasures."""
    return {
        "org": org,
        "ns": namespace,
        "uid": user_id or "",
        "any_user": user_id is None,
        "since": int(since_s),
        "margin": int(margin_s),
        "skip_abandoned": skip_abandoned,
        "abandoned": ABANDONED_REASON_PREFIX,
    }
