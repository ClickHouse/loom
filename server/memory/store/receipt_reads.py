"""What every count of served reads over `loom.read_receipts` shares.

A receipt is written for every caller of a receipted op, a person looking at an item in
the dashboard included. A count of what an item was served to leaves those looks out
through these fragments, so every such count agrees on who read and which reads count.
`revision_pairs` and `revision_counts` are the two reads of one item's served receipts.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core.ch import caller_shaped
from server.memory.domain.read_receipts import RevisionCounts, ServedPair
from server.observability.consumer import INSPECTOR_CONSUMERS
from server.tasks.domain.session_runs import SESSION_RUN_ID_SQL

# Who read, as one value: the user the read ran as, else the token's subject, compared
# in lower case.
READER = "lowerUTF8(if(user_id = '-', actor, user_id))"

# A read a served count takes: one made under no inspecting consumer. A row with no
# consumer counts: the request named none, or the row was stored without the column.
SERVED = "consumer NOT IN {inspectors:Array(String)}"

# One item's range of the primary key, pruned by the window and the monthly partition.
_ITEM = (
    "org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}"
    " AND item_key = {key:String}"
)
_WINDOW = "ts >= {since:DateTime} AND ts < {until:DateTime}"
# An item's receipts grow with every read of it and the window is the caller's, so both
# reads are the caller's to shape: a cap refuses them and says what narrows them.
_NARROW = "a shorter window"


def served_params() -> dict[str, Any]:
    """The parameters `SERVED` binds: the inspecting consumers, from their one list."""
    return {"inspectors": list(INSPECTOR_CONSUMERS)}


def _item_params(
    org: str, ns: str, kind: str, key: str, since: datetime, until: datetime
) -> dict[str, Any]:
    return {
        "org": org,
        "ns": ns,
        "kind": kind,
        "key": key,
        "since": since,
        "until": until,
        **served_params(),
    }


async def revision_pairs(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    limit: int,
) -> list[ServedPair]:
    """The (version, content hash) pairs the item's served receipts hold in
    [`since`, `until`), most recently served first, at most `limit`."""
    with caller_shaped(_NARROW):
        rows = await ch.query_all(
            """
            SELECT version, content_sha256, count() AS receipts, max(ts) AS last_served
            FROM loom.read_receipts
            WHERE {item} AND {window} AND {served}
            GROUP BY version, content_sha256
            ORDER BY last_served DESC, version DESC, content_sha256
            LIMIT {lim:UInt32}
            """.replace("{item}", _ITEM)
            .replace("{window}", _WINDOW)
            .replace("{served}", SERVED),
            params={**_item_params(org, ns, kind, key, since, until), "lim": limit},
        )
    return [
        ServedPair(
            int(r["version"]), str(r["content_sha256"]), int(r["receipts"]), r["last_served"]
        )
        for r in rows
    ]


async def revision_counts(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    groups: Sequence[Sequence[tuple[int, str]]],
) -> list[RevisionCounts]:
    """The exact counts of the item's served receipts in [`since`, `until`) for each
    group of (version, content hash) pairs: `rev` is the group's place in `groups`, from
    1. A group with no receipt has no row, and a pair in no group is not counted."""
    pairs = [pair for group in groups for pair in group]
    revs = [n for n, group in enumerate(groups, start=1) for _ in group]
    with caller_shaped(_NARROW):
        rows = await ch.query_all(
            """
            SELECT rev, count() AS receipts, countIf(run_id = '-') AS unlabelled,
                   uniqExactIf(run_id, run_id != '-'
                               AND NOT match(run_id, {session_form:String})) AS runs,
                   uniqExactIf(run_id, match(run_id, {session_form:String})) AS session_runs,
                   uniqExact({reader}) AS readers,
                   min(ts) AS first_served, max(ts) AS last_served
            FROM (
                SELECT ts, run_id, user_id, actor,
                       {revs:Array(UInt16)}[indexOf({pairs:Array(Tuple(UInt64, String))},
                                                    (version, content_sha256))] AS rev
                FROM loom.read_receipts
                WHERE {item} AND {window} AND {served}
                  AND (version, content_sha256) IN {pairs:Array(Tuple(UInt64, String))}
            )
            GROUP BY rev
            """.replace("{item}", _ITEM)
            .replace("{window}", _WINDOW)
            .replace("{served}", SERVED)
            .replace("{reader}", READER),
            params={
                **_item_params(org, ns, kind, key, since, until),
                "pairs": pairs,
                "revs": revs,
                "session_form": SESSION_RUN_ID_SQL,
            },
        )
    return [
        RevisionCounts(
            int(r["rev"]),
            int(r["receipts"]),
            int(r["unlabelled"]),
            int(r["runs"]),
            int(r["session_runs"]),
            int(r["readers"]),
            r["first_served"],
            r["last_served"],
        )
        for r in rows
    ]
