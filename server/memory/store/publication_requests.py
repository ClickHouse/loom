"""loom.publication_requests: the publication requests a person whose row was kept opens
for the people who could disclose it (docs/architecture/labels.md, "Publication requests").

A request is one row per state: opening it stores `open` at the lowest version
(`_OPEN_VERSION`), and each later state (`declined`, `published`, `withdrawn`, `gone`) stores
the request again at the default, its insert time, which the `FINAL` reads keep. Two calls that
read the same last request store the same open request (`publish_requests._request_id`), so
the later of them may land after a close of the earlier: at the lowest version it never
outranks that close. Every write is acknowledged by a majority of the table's replicas, so the
sequentially consistent reads here and the holders' reads in `namespace_labels` see it.
A request's `memory_id`, `requester` and `holders` are the same in every version of its row,
so they sit in PREWHERE under FINAL, which then merges only the versions of the requests they
match; `state` changes and is filtered after it. Reads by row are served by `memory_bloom`;
closed requests stay, so no read takes every request of an org.
`publication_requests_pg` keeps them under the Postgres memory authority.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from server.core import ch, pg, set_ids
from server.core.ch_writes import sequential_quorum_insert_settings
from server.core.datetimes import to_naive_utc

TABLE: Final = "loom.publication_requests"
OPEN: Final = "open"
DECLINED: Final = "declined"
PUBLISHED: Final = "published"
# A new version of the row: the version the request was opened on is no longer the row.
WITHDRAWN: Final = "withdrawn"
# The row left: its version was deleted or moved, so no one is served it.
GONE: Final = "gone"
STATES: Final = (OPEN, DECLINED, PUBLISHED, WITHDRAWN, GONE)
# The requests of one row one read keeps, the newest first.
# not a setting: one open request per target, and a row is requested for few targets
ROW_REQUESTS_MAX: Final = 200
# The closed time of an open request in ClickHouse, which stores no null there.
_NEVER: Final = datetime(1970, 1, 1)
# The version an open request is stored at in ClickHouse: below every close's (module
# docstring).
_OPEN_VERSION: Final = 1

_COLUMNS: Final = (
    "request_id, namespace, toString(memory_id) AS memory_id, label_set_id, content_sha256,"
    " target, requester, holders, toString(state) AS state, opened_at, closed_at"
)
# Filtered inside: past `toString(memory_id) AS memory_id` the WHERE would read the alias, a
# String no UUID compares with, and `memory_bloom` would prune nothing.
_OF_ROW_SQL: Final = f"""
SELECT {_COLUMNS}
FROM (
    SELECT *
    FROM {TABLE} FINAL
    PREWHERE org = {{org:String}} AND memory_id = {{mid:UUID}}
)
ORDER BY opened_at DESC, request_id
LIMIT {{cap:UInt32}}
"""
_BY_IDS_SQL: Final = f"""
SELECT {_COLUMNS}
FROM {TABLE} FINAL
WHERE org = {{org:String}} AND request_id IN {{rids:Array(String)}}
LIMIT {{cap:UInt32}}
"""
# The newest request of each row and target one of `spellings` opened, when it was declined:
# the worklist's `publication_declined`. FINAL merges only those persons' requests.
_DECLINED_SQL: Final = f"""
SELECT {_COLUMNS}
FROM (
    SELECT *
    FROM {TABLE} FINAL
    PREWHERE org = {{org:String}} AND requester IN {{spellings:Array(String)}}
    ORDER BY opened_at DESC
    LIMIT 1 BY memory_id, target
)
WHERE state = 'declined'
ORDER BY closed_at DESC, request_id
LIMIT {{cap:UInt32}}
"""


@dataclass(frozen=True, slots=True)
class Request:
    """One publication request: the version of the row `memory_id` stored in the shadow
    `namespace` under `label_set_id` with the content `content_sha256`, which `requester`
    asked on `opened_at` to publish to `target`, and the people it named who could
    (`holders`). `closed_at` is None while the request is open."""

    request_id: str
    namespace: str
    memory_id: str
    label_set_id: int
    content_sha256: str
    target: str
    requester: str
    holders: tuple[str, ...]
    state: str
    opened_at: datetime
    closed_at: datetime | None = None


def _uuid(text: str) -> str | None:
    try:
        return str(UUID(text))
    except ValueError:
        return None


def request_of(r: Mapping[str, Any]) -> Request:
    """A request as a row of either store holds it."""
    closed = r.get("closed_at")
    closed_at = None if closed is None else to_naive_utc(closed)
    return Request(
        request_id=str(r["request_id"]),
        namespace=str(r["namespace"]),
        memory_id=str(r["memory_id"]),
        label_set_id=set_ids.u64(int(r["label_set_id"])),
        content_sha256=str(r["content_sha256"]),
        target=str(r["target"]),
        requester=str(r["requester"]),
        holders=tuple(str(h) for h in r.get("holders") or ()),
        state=str(r["state"]),
        opened_at=to_naive_utc(r["opened_at"]),
        closed_at=None if closed_at is None or closed_at <= _NEVER else closed_at,
    )


def _row(org: str, r: Request) -> dict[str, Any]:
    """`r` as ClickHouse stores it: an open request at `_OPEN_VERSION`, a closed one at the
    table's default version."""
    version = {"version": _OPEN_VERSION} if r.state == OPEN else {}
    return {
        **version,
        "org": org,
        "request_id": r.request_id,
        "namespace": r.namespace,
        "memory_id": UUID(r.memory_id),
        "label_set_id": r.label_set_id,
        "content_sha256": r.content_sha256,
        "target": r.target,
        "requester": r.requester,
        "holders": list(r.holders),
        "state": r.state,
        "opened_at": r.opened_at,
        "closed_at": r.closed_at or _NEVER,
    }


async def insert(org: str, request: Request) -> None:
    """Store `request` as opened, acknowledged by a majority of the table's replicas."""
    if pg.enabled():
        from server.memory.store import publication_requests_pg

        await publication_requests_pg.insert(org, request)
        return
    with ch.query_tag("publication_requests.insert"):
        await ch.get_client().insert(
            TABLE, [_row(org, request)], settings=sequential_quorum_insert_settings()
        )


async def close(org: str, states: Mapping[str, str], at: datetime) -> None:
    """Store each request of `states` (request id -> the state it closes as) that is still
    open as its state, closed at `at`, in one write: a request already closed keeps its
    state. Postgres updates the open ones in one statement; ClickHouse reads them once and
    stores a newer version of each request read open."""
    if not states:
        return
    if pg.enabled():
        from server.memory.store import publication_requests_pg

        await publication_requests_pg.close(org, states, at)
        return
    rows = [
        _row(org, replace(r, state=states[r.request_id], closed_at=at))
        for r in await _by_ids(org, sorted(states))
        if r.state == OPEN
    ]
    if not rows:
        return
    with ch.query_tag("publication_requests.close"):
        await ch.get_client().insert(TABLE, rows, settings=sequential_quorum_insert_settings())


async def of_row(org: str, memory_id: str) -> list[Request]:
    """The requests of the row `memory_id`, every state, the newest first, at most
    `ROW_REQUESTS_MAX`: read with sequential consistency. An id that is no UUID has none."""
    mid = _uuid(memory_id)
    if mid is None:
        return []
    if pg.enabled():
        from server.memory.store import publication_requests_pg

        return await publication_requests_pg.of_row(org, mid, ROW_REQUESTS_MAX)
    with ch.query_tag("publication_requests.of_row"), ch.sequential_reads():
        rows = await ch.get_client().query_all(
            _OF_ROW_SQL,
            {"org": org, "mid": mid, "cap": ROW_REQUESTS_MAX},
            settings=ch.decision_settings(),
        )
    return [request_of(r) for r in rows]


async def by_id(org: str, request_id: str) -> Request | None:
    """The request `request_id`, read with sequential consistency; None when none is
    stored."""
    if not request_id:
        return None
    if pg.enabled():
        from server.memory.store import publication_requests_pg

        return await publication_requests_pg.by_id(org, request_id)
    found = await _by_ids(org, [request_id])
    return found[0] if found else None


async def _by_ids(org: str, request_ids: Sequence[str]) -> list[Request]:
    """The requests `request_ids` as ClickHouse stores them now, read with sequential
    consistency."""
    with ch.query_tag("publication_requests.by_id"), ch.sequential_reads():
        rows = await ch.get_client().query_all(
            _BY_IDS_SQL,
            {"org": org, "rids": list(request_ids), "cap": len(request_ids)},
            settings=ch.decision_settings(),
        )
    return [request_of(r) for r in rows]


async def declined_for(org: str, spellings: Collection[str], limit: int) -> list[Request]:
    """The declined requests one of `spellings` opened that no later request of the same row
    and target replaced, the newest close first, at most `limit`."""
    wanted = sorted(set(spellings))
    if not wanted or limit <= 0:
        return []
    if pg.enabled():
        from server.memory.store import publication_requests_pg

        return await publication_requests_pg.declined_for(org, wanted, limit)
    with ch.query_tag("publication_requests.declined"):
        rows = await ch.get_client().query_all(
            _DECLINED_SQL, {"org": org, "spellings": wanted, "cap": limit}
        )
    return [request_of(r) for r in rows]
