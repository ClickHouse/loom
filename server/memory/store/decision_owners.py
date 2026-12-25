"""The open decisions a set of owners holds: one predicate over a decision's memory row and
the statement that counts its rows by owner (docs/architecture/decision-lineage.md, Owners
who left).

An owner is matched by the people tags its person keys ride (`decision:owner:<key>`), never
by a name: two people may share one. A decision is open while its row is served (not
deleted, superseded, rejected or expired) and carries no known outcome, whatever its date
and whether a person confirmed it."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import label_scope
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.decision_schema import OUTCOME_KNOWN_TAG
from server.memory.domain.temporal_sql import served_status_sql

# One row a decision's owner: each row's owner tags among `owner_tags` mapped to the number
# of the person they name, so a person holding several keys counts a decision once. FINAL
# keeps each row's newest version, so a tag a later write replaced matches nothing.
_COUNT: Final = """
SELECT person, count() AS open, min(said) AS oldest_at, argMin(memory_key, said) AS oldest_key
FROM (
  SELECT arrayJoin(arrayDistinct(arrayMap(
           t -> transform(t, {owner_tags:Array(String)}, {owner_people:Array(UInt32)},
                          toUInt32(0)),
           arrayFilter(t -> has({owner_tags:Array(String)}, t), tags)))) AS person,
         ifNull(valid_at, created_at) AS said, memory_key
  FROM loom.memory FINAL
  WHERE org = {org:String} AND /*names*/ AND /*open*/
)
GROUP BY person
ORDER BY oldest_at, person"""


def open_owned_sql() -> str:
    """The predicate of an open decision row whose owner tags hold one of
    `{owner_tags:Array(String)}`: typed `decision`, served now, and with no known outcome."""
    return (
        "memory_type = 'decision' AND tombstoned_at IS NULL"
        f" AND {served_status_sql()}"
        " AND (expires_at IS NULL OR expires_at > now())"
        f" AND NOT has(tags, '{OUTCOME_KNOWN_TAG}')"
        " AND hasAny(tags, {owner_tags:Array(String)})"
    )


class OwnerCount(NamedTuple):
    person: int  # the number `owners` gives the person's tags
    open: int
    oldest_at: datetime  # the oldest counted decision's said time, else its write time
    oldest_key: str  # that decision's key


async def count_by_owner(
    org: str,
    namespace: str | None,
    owners: Mapping[str, int],
    *,
    ch: _CHClient | None = None,
) -> list[OwnerCount]:
    """The open decisions of each person among `owners` (an owner tag to the number of the
    person it names, each above 0), oldest first: in `namespace`, or with None in every
    namespace of `org`, under the request's label condition. One statement; none for no
    owners."""
    if not owners:
        return []
    tags = sorted(owners)
    params: dict[str, Any] = {
        "org": org,
        "owner_tags": tags,
        "owner_people": [owners[t] for t in tags],
    }
    sql = await label_scope.filled(
        _COUNT.replace("/*open*/", open_owned_sql()),
        params,
        org=org,
        targets=None if namespace is None else [namespace],
    )
    rows = await (ch or _default_client()).query_all(sql, params)
    return [
        OwnerCount(int(r["person"]), int(r["open"]), r["oldest_at"], str(r["oldest_key"]))
        for r in rows
    ]
