"""Row builder and statements for `loom.entity_records`, the records of a namespace's
entity kinds (docs/architecture/entity-identity.md#entity-kinds-and-records).

Every read is keyed by `(org, namespace, kind, key)`, the table's sort key, or by its
match-key bloom index, and takes FINAL. A read that serves records applies the history
window through `LIVE_WINDOW`, the one text every such read splices, bound from
`knowledge_entity_catalog_history_days`. The builder takes the time and version from its
caller: no builder reads the clock.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import ch_params
from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.entity_kinds import EntityRecord, RecordInput

TABLE: Final = "loom.entity_records"
# Every column a write sets, in schema order.
COLUMNS: Final = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "kind",
    "key",
    "origin",
    "partition",
    "names",
    "name_keys",
    "aliases",
    "match_keys",
    "person_keys",
    "attributes",
    "state",
    "retired_at",
    "first_seen",
    "last_seen",
    "digest",
    "version",
)
# A record a read serves: live, or retired within the history window.
LIVE_WINDOW: Final = (
    "(state = 'live' OR retired_at > now64(3) - toIntervalDay({history_days:UInt16}))"
)
_RECORD: Final = (
    "namespace, kind, key, origin, partition, names, name_keys, aliases, match_keys, "
    "attributes, toString(state) AS state, retired_at, first_seen, last_seen, version"
)
_OWNERS: Final = (
    "SELECT key, origin, toString(state) AS state, digest, first_seen, version "
    f"FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String} "
    "AND key IN {keys:Array(String)}"
)
# (namespace, kind, key) completes the sort key, so FINAL serves at most one row per
# namespace and key: the limit, bound to the namespaces times a chunk's keys, never cuts a
# record asked for.
_BY_KEYS: Final = (
    f"SELECT {_RECORD} FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND kind = {kind:String} "
    "AND key IN {keys:Array(String)} "
    f"AND {LIVE_WINDOW} LIMIT {{limit:UInt32}}"
)
# A row per held match key, at most `limit` holders of each in each namespace, so one key's
# many holders never crowd out another key's, nor one namespace's another's.
_BY_MATCH_KEYS: Final = (
    f"SELECT mk, {_RECORD} FROM {TABLE} FINAL "
    "ARRAY JOIN arrayIntersect(match_keys, {mks:Array(String)}) AS mk "
    "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND kind = {kind:String} "
    "AND hasAny(match_keys, {mks:Array(String)}) "
    f"AND {LIVE_WINDOW} ORDER BY mk, namespace, key LIMIT {{limit:UInt32}} BY mk, namespace"
)


class Owner(NamedTuple):
    """The newest row of a key, as a write reads it to decide who owns the key."""

    origin: str
    state: str
    digest: str
    first_seen: datetime
    version: int


def record_row(
    org: str,
    namespace: str,
    kind: str,
    origin: str,
    r: RecordInput,
    *,
    actor: str,
    source_class: str,
    first_seen: datetime,
    now: datetime,
    version: int,
    digest: str,
) -> dict[str, Any]:
    """One live version of a record, written at `now` and keeping `first_seen`."""
    return {
        "org": org,
        "namespace": namespace,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": actor,
        "source_class": source_class,
        "kind": kind,
        "key": r.key,
        "origin": origin,
        "partition": r.partition,
        "names": list(r.names),
        "name_keys": list(r.name_keys),
        "aliases": list(r.aliases),
        "match_keys": list(r.match_keys),
        "person_keys": list(r.person_keys),
        "attributes": dict(r.attributes),
        "state": "live",
        "retired_at": None,
        "first_seen": first_seen,
        "last_seen": now,
        "digest": digest,
        "version": version,
    }


def _record(row: dict[str, Any]) -> EntityRecord:
    retired = row.get("retired_at")
    return EntityRecord(
        namespace=str(row["namespace"]),
        kind=str(row["kind"]),
        key=str(row["key"]),
        origin=str(row["origin"]),
        partition=str(row["partition"]),
        names=tuple(row["names"]),
        name_keys=tuple(row["name_keys"]),
        aliases=tuple(row["aliases"]),
        match_keys=tuple(row["match_keys"]),
        attributes=dict(row["attributes"]),
        state=str(row["state"]),
        retired_at=to_naive_utc(retired) if retired else None,
        first_seen=to_naive_utc(row["first_seen"]),
        last_seen=to_naive_utc(row["last_seen"]),
        version=int(row["version"]),
    )


async def owners(
    org: str, namespace: str, kind: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, Owner]:
    """The newest row of each of `keys` that has one: its origin, state, digest, first
    sighting and version. Decision statements, read in order: they decide whether a write
    may take a key."""
    client = ch or _default_client()
    out: dict[str, Owner] = {}
    with decision_reads(), sequential_reads():
        for part in ch_params.chunks(sorted(set(keys))):
            rows = await client.query_all(
                _OWNERS, params={"org": org, "ns": namespace, "kind": kind, "keys": part}
            )
            for r in rows:
                out[str(r["key"])] = Owner(
                    str(r["origin"]),
                    str(r["state"]),
                    str(r["digest"]),
                    to_naive_utc(r["first_seen"]),
                    int(r["version"]),
                )
    return out


async def insert(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One statement of record rows built by `record_row`."""
    if rows:
        await (ch or _default_client()).insert(TABLE, list(rows))


async def by_keys(
    org: str,
    namespaces: Sequence[str],
    kind: str,
    keys: Sequence[str],
    *,
    history_days: int,
    ch: _CHClient | None = None,
) -> list[EntityRecord]:
    """The served records of `kind` in `namespaces` whose key is one of `keys`, all of
    them: point reads on the sort key, one per chunk of keys."""
    if not namespaces or not keys:
        return []
    client = ch or _default_client()
    nss = sorted(set(namespaces))
    out: list[EntityRecord] = []
    for part in ch_params.chunks(sorted(set(keys))):
        rows = await client.query_all(
            _BY_KEYS,
            params={
                "org": org,
                "nss": nss,
                "kind": kind,
                "keys": part,
                "history_days": history_days,
                "limit": len(nss) * len(part),
            },
        )
        out += (_record(r) for r in rows)
    return out


async def by_match_keys(
    org: str,
    namespaces: Sequence[str],
    kind: str,
    match_keys: Sequence[str],
    *,
    history_days: int,
    limit: int,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], list[EntityRecord]]:
    """(namespace, match key) for each of `namespaces` and `match_keys` -> the served
    records of `kind` in that namespace that hold that key, by key, at most `limit` of
    each; a pair no record holds is absent. Each statement binds every namespace and a
    chunk of keys."""
    if not namespaces or not match_keys:
        return {}
    client = ch or _default_client()
    out: dict[tuple[str, str], list[EntityRecord]] = {}
    for part in ch_params.chunks(sorted(set(match_keys))):
        rows = await client.query_all(
            _BY_MATCH_KEYS,
            params={
                "org": org,
                "nss": sorted(set(namespaces)),
                "kind": kind,
                "mks": part,
                "history_days": history_days,
                "limit": limit,
            },
        )
        for r in rows:
            out.setdefault((str(r["namespace"]), str(r["mk"])), []).append(_record(r))
    return out
