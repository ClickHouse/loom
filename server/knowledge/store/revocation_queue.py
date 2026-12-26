"""The revocation purge queue: one `loom.code_index_state` row per source whose credential
was revoked while the source was rolling, filed under the source's registry namespace and
keyed `knowledge_source_revocation:<source id>`, under either storage authority
(docs/architecture/source-governance.md, "Revocation of a rolling source").

The key prefix is the queue's own: the retirement worker pages `knowledge_source_retire:`
alone, so no build that predates this queue runs a restorable retirement on its entry.
Each write is a full version row, its version the column's default (the server's
nanosecond clock), so a later write wins. The entry holds ids, a name, times and counts:
no document content."""

from __future__ import annotations

import json
import logging
from collections.abc import Collection
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Final, Literal, NamedTuple, get_args

from server.core.ch import decision_reads
from server.core.datetimes import parse_iso_aware
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.removals import COPIES_PURGED, SOURCE_REMOVED

log = logging.getLogger(__name__)

TABLE: Final = "loom.code_index_state"
PREFIX: Final = "knowledge_source_revocation:"
PAGE_SIZE: Final = 40  # not a setting: the entries one pass reads at a time
LISTED: Final = 100  # not a setting: the pending entries of one namespace a source list reads

# `not_rolling`: the copies keep their restorable retirement and no purge ran, as the
# source was no longer rolling, or its mode was never read before its row went.
# `cancelled`: the source read its upstream again after the revocation (a worker's turn
# ended without an error) before its copies were walked, or the removal that queued the
# entry failed before it retired the source, so the copies are its own again.
State = Literal["pending", "done", "not_rolling", "cancelled"]
# What told Loom of the revocation: a connected account stopped (a disconnect, a refused
# refresh) or a shared credential's token refused on turns far enough apart, a worker
# reported its access withdrawn, or the source was removed while rolling, whose terms keep
# no copy once it is gone.
Cause = Literal["credential_revoked", "access_revoked", "source_removed"]
CAUSES: Final[tuple[Cause, ...]] = get_args(Cause)
_STATES: Final[tuple[State, ...]] = get_args(State)
# The cause of a revocation's removal records and of its receipt, `access_revoked`
# included: a queue cause, never a removal cause.
REVOKED_CAUSE: Final = "credential_revoked"
REMOVAL_CAUSES: Final = (REVOKED_CAUSE, SOURCE_REMOVED)


def removal_cause_of(cause: str) -> str:
    """The removal cause of a new entry queued for `cause`: `source_removed` for a
    removal, else `REVOKED_CAUSE`."""
    return SOURCE_REMOVED if cause == SOURCE_REMOVED else REVOKED_CAUSE


@dataclass(frozen=True, slots=True)
class Revocation:
    org: str
    namespace: str  # the registry row's
    name: str
    source_id: str
    kind: str
    # Every namespace the copies can be in, walked in order: the namespace, or a mirrored
    # source's mirror, and for a worker source both while its namespace has a mirror.
    homes: tuple[str, ...]
    tag: str  # the tag a native source's sync gives its copies; '' for a worker source
    prefix: str  # the address prefix of a worker source's copies; '' for a native source
    cause: Cause
    learned_at: datetime  # UTC, to the second
    due_by: datetime  # UTC: learned_at plus the purge bound read when it was queued
    # The cause of the entry's removal records and of its receipt, which every read of
    # those records is keyed on: set when the entry is written new (`removal_cause_of`)
    # and kept after. A removal that turns a pending revocation into its own keeps the
    # revocation's, which the records its walk wrote name, and so does a new entry that
    # takes over a done one's deferrals. No default: each entry built states it.
    removal_cause: str
    # Whether the mode read `rolling` when the entry was queued; False: it was unread then.
    mode_read: bool = True
    # The registry row's version the entry was last queued from: a revocation from a
    # newer row adds the homes that row reaches.
    row_version: int = 0
    state: State = "pending"
    walked: int = 0  # the homes whose copy walk is over
    after_uri: str = ""  # the copy walk's position in `homes[walked]`
    receipts_walked: int = 0  # the homes whose copies' read receipts are deleted
    # The receipts delete's position in `homes[receipts_walked]`: an address hash.
    receipts_after: str = ""
    removed: int = 0
    purged: int = 0
    deferred: int = 0
    hold_ids: tuple[int, ...] = ()
    done_at: datetime | None = None
    # From when the records a hold's release takes out of `deferred` have their copies'
    # read receipts left to delete: set as the finish begins, or taken from the done entry
    # a new one replaced.
    released_since: datetime | None = None
    # Set when the entry replaced a done one whose copies a hold still deferred: the
    # learned time of that earlier revocation, from which its deferred records count.
    deferred_since: datetime | None = None

    @property
    def key(self) -> str:
        return state_key(self.source_id)


def state_key(source_id: str) -> str:
    return PREFIX + source_id


_TIMES: Final = ("learned_at", "due_by", "done_at", "released_since", "deferred_since")


def _detail(item: Revocation) -> str:
    body = asdict(item)
    for k in ("org", "namespace", "state"):
        body.pop(k)
    for k in _TIMES:
        body[k] = body[k].isoformat() if body[k] is not None else ""
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def _readable(item: Revocation) -> bool:
    """Whether the entry names where its copies are and how they are found: a tag or a
    prefix (an empty prefix would match every copy of a home), and a walk and a receipts
    delete inside its homes."""
    return (
        bool(item.homes)
        and bool(item.tag or item.prefix)
        and max(item.walked, item.receipts_walked) <= len(item.homes)
    )


class PendingPage(NamedTuple):
    """One page of the pending entries (or of the done ones a hold defers copies of):
    those this build reads, and the rows the page held and the key of its last, which the
    next page starts after whatever this build read."""

    entries: list[Revocation]
    rows: int
    last: tuple[str, str, str]

    @property
    def full(self) -> bool:
        return self.rows >= PAGE_SIZE


def _parsed(row: dict[str, Any]) -> Revocation | None:
    """The entry a row holds; None for one this build cannot read, such as one missing a
    field this build writes, but for `removal_cause`: an entry an earlier build wrote names
    none and reads its cause's."""
    try:
        d = json.loads(row["detail"])
        learned, due = parse_iso_aware(d["learned_at"]), parse_iso_aware(d["due_by"])
        done = parse_iso_aware(d["done_at"]) if d["done_at"] else None
        released = parse_iso_aware(d["released_since"]) if d["released_since"] else None
        held = parse_iso_aware(d["deferred_since"]) if d["deferred_since"] else None
        state, cause = str(row["state_value"]), str(d["cause"])
        # An entry an earlier build wrote names no removal cause: its cause's.
        removal_cause = str(d.get("removal_cause") or removal_cause_of(cause))
        if learned is None or due is None or (d["done_at"] and done is None):
            raise ValueError("unreadable time")
        if (d["released_since"] and released is None) or (d["deferred_since"] and held is None):
            raise ValueError("unreadable time")
        if state not in _STATES or cause not in CAUSES or removal_cause not in REMOVAL_CAUSES:
            raise ValueError("unreadable entry")
        item = Revocation(
            org=str(row["org"]),
            namespace=str(row["namespace"]),
            name=str(d["name"]),
            source_id=str(d["source_id"]),
            kind=str(d["kind"]),
            homes=tuple(str(h) for h in d["homes"]),
            tag=str(d["tag"]),
            prefix=str(d["prefix"]),
            cause=cause,
            learned_at=learned,
            due_by=due,
            removal_cause=removal_cause,
            mode_read=bool(d["mode_read"]),
            row_version=int(d["row_version"]),
            state=state,
            walked=int(d["walked"]),
            after_uri=str(d["after_uri"]),
            receipts_walked=int(d["receipts_walked"]),
            receipts_after=str(d["receipts_after"]),
            removed=int(d["removed"]),
            purged=int(d["purged"]),
            deferred=int(d["deferred"]),
            hold_ids=tuple(int(h) for h in d["hold_ids"]),
            done_at=done,
            released_since=released,
            deferred_since=held,
        )
    except (KeyError, TypeError, ValueError):
        return None
    return item if row["state_key"] == item.key and _readable(item) else None


async def write(item: Revocation, *, ch: _CHClient | None = None) -> None:
    """A full version row of the entry. ValueError for one that names no home, neither a
    tag nor a prefix, or a walk or a receipts delete past its homes: an empty prefix would
    match every copy of its home."""
    if not _readable(item):
        raise ValueError("a revocation entry names its homes and the tag or prefix of its copies")
    await (ch or _default_client()).insert(
        TABLE,
        [
            {
                "org": item.org,
                "namespace": item.namespace,
                "state_key": item.key,
                "state_value": item.state,
                "detail": _detail(item),
            }
        ],
    )


async def of_sources(
    org: str, namespace: str, source_ids: list[str], *, ch: _CHClient | None = None
) -> dict[str, Revocation]:
    """{source id: its entry} of the sources of one namespace that have one: a decision
    statement, as a queue that misses a pending entry would write a second one."""
    if not source_ids:
        return {}
    keys = sorted({state_key(s) for s in source_ids})
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT org, namespace, state_key, state_value, detail FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND state_key IN {keys:Array(String)} LIMIT {limit:UInt32}",
            params={"org": org, "ns": namespace, "keys": keys, "limit": len(keys)},
        )
    found = [item for r in rows if (item := _parsed(dict(r))) is not None]
    if len(found) < len(rows):
        log.warning("revocation purge: %d entries this build cannot read", len(rows) - len(found))
    return {item.source_id: item for item in found}


async def pending_in(
    org: str, namespace: str, *, listed: Collection[str] = (), ch: _CHClient | None = None
) -> list[Revocation]:
    """The pending entries of the namespace's sources but those of `listed` (source ids),
    by name, `LISTED` at most: a source list answers those of the sources it no longer
    lists, such as a connected source whose account stopped. A display read: an entry it
    misses is still purged."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT org, namespace, state_key, state_value, detail FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND startsWith(state_key, {prefix:String}) AND state_value = 'pending' "
        "AND state_key NOT IN {listed:Array(String)} "
        "ORDER BY JSONExtractString(detail, 'name'), state_key LIMIT {limit:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "prefix": PREFIX,
            "listed": sorted({state_key(s) for s in listed}),
            "limit": LISTED,
        },
    )
    return [item for r in rows if (item := _parsed(dict(r))) is not None]


_PAST: Final = "AND (org, namespace, state_key) > ({org:String}, {ns:String}, {key:String})"
_PENDING: Final = f"startsWith(state_key, {{prefix:String}}) AND state_value = 'pending' {_PAST}"
# Done with copies a hold defers: a release can take some out since the finish.
_HELD: Final = (
    "startsWith(state_key, {prefix:String}) AND state_value = 'done' "
    f"AND JSONExtractUInt(detail, 'deferred') > 0 {_PAST}"
)


def _past(after: tuple[str, str, str]) -> dict[str, str]:
    return {"prefix": PREFIX, "org": after[0], "ns": after[1], "key": after[2]}


async def pending_page(after: tuple[str, str, str], *, ch: _CHClient | None = None) -> PendingPage:
    """The next `PAGE_SIZE` pending rows past `after` (org, namespace, key) in key order,
    the entries of those this build reads. A decision statement: a short page leaves
    copies served past their bound."""
    return await _page(_PENDING, after, ch)


async def held_page(after: tuple[str, str, str], *, ch: _CHClient | None = None) -> PendingPage:
    """The next `PAGE_SIZE` done rows past `after` that count copies a legal hold defers,
    as `pending_page` reads its rows. A decision statement: an entry it misses keeps the
    read receipts of a copy a release removed."""
    return await _page(_HELD, after, ch)


async def _page(where: str, after: tuple[str, str, str], ch: _CHClient | None) -> PendingPage:
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT org, namespace, state_key, state_value, detail FROM {TABLE} FINAL "
            f"WHERE {where} ORDER BY org, namespace, state_key LIMIT {PAGE_SIZE}",
            params=_past(after),
        )
    entries = [item for r in rows if (item := _parsed(dict(r))) is not None]
    if not rows:
        return PendingPage(entries, 0, after)
    last = rows[-1]
    return PendingPage(
        entries, len(rows), (str(last["org"]), str(last["namespace"]), str(last["state_key"]))
    )


async def pending_count(after: tuple[str, str, str], *, ch: _CHClient | None = None) -> int:
    """The pending rows past `after` (org, namespace, key): what a pass cut by its share
    leaves, in one statement."""
    row = await (ch or _default_client()).query_one(
        f"SELECT count() AS n FROM {TABLE} FINAL WHERE {_PENDING}", params=_past(after)
    )
    return int((row or {}).get("n") or 0)


async def receipt_filed(item: Revocation, *, ch: _CHClient | None = None) -> bool:
    """Whether the entry's receipt is in its namespace's audit log already: a pass whose
    write of the finished entry failed after its receipt finds it, and files no second
    one. A decision statement, on the log's key prefix from the entry's learned time."""
    with decision_reads():
        row = await (ch or _default_client()).query_one(
            "SELECT count() AS n FROM loom.audit_log "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND event_type = {event:String} AND ts >= {since:DateTime64(3, 'UTC')} "
            "AND JSONExtractString(subject, 'source_id') = {source_id:String} "
            "AND JSONExtractString(subject, 'learned_at') = {learned:String}",
            params={
                "org": item.org,
                "ns": item.namespace,
                "event": COPIES_PURGED,
                "since": item.learned_at,
                "source_id": item.source_id,
                "learned": item.learned_at.isoformat(),
            },
        )
    return bool(int((row or {}).get("n") or 0))


async def overdue(*, ch: _CHClient | None = None) -> int:
    """The pending entries past their `due_by`, deployment-wide."""
    row = await (ch or _default_client()).query_one(
        f"SELECT count() AS n FROM {TABLE} FINAL "
        "WHERE startsWith(state_key, {prefix:String}) AND state_value = 'pending' "
        "AND parseDateTime64BestEffortOrNull(JSONExtractString(detail, 'due_by'), 3, 'UTC') "
        "< now64(3)",
        params={"prefix": PREFIX},
    )
    return int((row or {}).get("n") or 0)
