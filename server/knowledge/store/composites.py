"""`loom.knowledge_composites`: the declared versions of a namespace's composite reads.

One row per (name, digest). A version's state moves by a new version of its row; every
read takes FINAL with sequential consistency and the query condition cache off, since
each read decides what serves or what a change writes.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final, Literal

from server.core import ch
from server.core.rmt_carry import register

log = logging.getLogger(__name__)

TABLE: Final = "loom.knowledge_composites"
State = Literal["pending", "approved", "superseded", "removed"]
COLUMNS: Final[tuple[str, ...]] = (
    "org",
    "namespace",
    "name",
    "digest",
    "description",
    "declaration",
    "state",
    "set_at",
    "approved_at",
    "agent",
    "user_id",
    "session_id",
    "version",
)
# A later build's columns survive this build's rewrite of a row.
register(TABLE, key=("org", "namespace", "name", "digest"), columns=COLUMNS)
# not a setting: the digests one name's read takes; superseded history grows with each
# set, and the audit log keeps all of it
ROWS_MAX: Final = 1_000

# A version that serves or waits for approval. An instance export counts the names with one.
LIVE: Final = "state IN ('pending', 'approved')"
# The pending and approved rows first, so the cap never drops one a change must rewrite.
_ROWS_SQL: Final = f"""
SELECT {", ".join(COLUMNS)}
FROM {TABLE} FINAL
WHERE org = {{org:String}} AND namespace = {{ns:String}} AND name = {{name:String}}
ORDER BY {LIVE} DESC, set_at DESC, digest
LIMIT {{cap:UInt32}}
"""
_SERVING_SQL: Final = f"""
SELECT {", ".join(COLUMNS)}
FROM {TABLE} FINAL
WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
  AND (empty({{names:Array(String)}}) OR name IN {{names:Array(String)}})
  AND state = 'approved'
ORDER BY namespace, name, approved_at DESC
LIMIT {{cap:UInt32}}
"""
_LISTING_SQL: Final = f"""
SELECT {", ".join(COLUMNS)}
FROM {TABLE} FINAL
WHERE org = {{org:String}} AND namespace = {{ns:String}}
  AND ({{name:String}} = '' OR name = {{name:String}})
  AND state IN {{states:Array(String)}}
ORDER BY name, state, set_at DESC
LIMIT {{cap:UInt32}}
"""
_NAMES_SQL: Final = f"""
SELECT uniqExact(name) AS names
FROM {TABLE} FINAL
WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {LIVE}
"""


@dataclass(frozen=True, slots=True)
class CompositeRow:
    org: str
    namespace: str
    name: str
    digest: str
    description: str
    declaration: str
    state: State
    set_at: datetime
    approved_at: datetime | None
    version: int
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"

    def with_state(self, state: State, version: int) -> CompositeRow:
        return replace(self, state=state, version=version)

    def approved(self, *, at: datetime, version: int) -> CompositeRow:
        return replace(self, state="approved", approved_at=at, version=version)

    def as_row(self) -> dict[str, Any]:
        return {c: getattr(self, c) for c in COLUMNS}


def _row(r: dict[str, Any]) -> CompositeRow:
    return CompositeRow(
        org=str(r["org"]),
        namespace=str(r["namespace"]),
        name=str(r["name"]),
        digest=str(r["digest"]),
        description=str(r["description"]),
        declaration=str(r["declaration"]),
        state=r["state"],
        set_at=r["set_at"],
        approved_at=r["approved_at"],
        version=int(r["version"]),
        agent=str(r["agent"]),
        user_id=str(r["user_id"]),
        session_id=str(r["session_id"]),
    )


async def _read(sql: str, params: dict[str, Any]) -> list[CompositeRow]:
    with ch.sequential_reads(), ch.decision_reads():
        return [_row(r) for r in await ch.get_client().query_all(sql, params)]


async def rows(org: str, namespace: str, name: str) -> list[CompositeRow]:
    """The digests of one name, at most ROWS_MAX: its pending and approved ones, then the
    rest, each group the newest set first."""
    return await _read(_ROWS_SQL, {"org": org, "ns": namespace, "name": name, "cap": ROWS_MAX})


async def serving(
    org: str, namespaces: Sequence[str], *, names: Collection[str] = (), cap: int
) -> list[CompositeRow]:
    """The approved digest of each name of `namespaces`, of `names` alone when given, in
    name order; at most `cap` rows. Two approved digests of one name would be a broken
    write: the one approved last serves, and the other is logged."""
    wanted = sorted(set(namespaces))
    if not wanted:
        return []
    params = {"org": org, "nss": wanted, "names": sorted(set(names)), "cap": max(cap, 0)}
    found = await _read(_SERVING_SQL, params)
    out: dict[tuple[str, str], CompositeRow] = {}
    for r in found:
        if (r.namespace, r.name) in out:
            log.warning("composite_two_approved %s/%s keeps the newest", r.namespace, r.name)
            continue
        out[(r.namespace, r.name)] = r
    return list(out.values())


async def listing(
    org: str, namespace: str, *, name: str, states: Sequence[State], cap: int
) -> list[CompositeRow]:
    """The rows of one namespace in `states`, of `name` alone when given, by name; at most
    `cap`."""
    return await _read(
        _LISTING_SQL,
        {"org": org, "ns": namespace, "name": name, "states": list(states), "cap": cap},
    )


async def names(org: str, namespace: str) -> int:
    """How many names of the namespace hold a pending or approved digest."""
    with ch.sequential_reads(), ch.decision_reads():
        row = await ch.get_client().query_one(_NAMES_SQL, {"org": org, "ns": namespace})
    return int((row or {}).get("names") or 0)


def next_version(held: Sequence[CompositeRow]) -> int:
    """A version past every row read, so a replica whose clock lags cannot write an
    older one."""
    return max(time.time_ns(), max((r.version for r in held), default=0) + 1)


async def write(written: Sequence[CompositeRow]) -> None:
    """Insert `written` in one block, visible to the next FINAL read."""
    if written:
        await ch.get_client().insert(
            TABLE,
            [r.as_row() for r in written],
            settings={"async_insert": 0, "wait_for_async_insert": 1},
        )
