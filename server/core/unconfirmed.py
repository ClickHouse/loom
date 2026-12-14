"""loom.memory_unconfirmed: under the Postgres authority on a replicated ClickHouse, the
rows ClickHouse acknowledged that no confirm has yet seen on every replica.

A replica serves an insert's part some time after the acknowledgement, so a search that
may read any replica keeps a marker for such rows until a confirm
(`server.memory.store.visibility`) sees them on every replica the cluster lists. A clear
of a searched delivery that no confirm covered inserts one marker per cleared delivery per
searched table, in its own transaction (`pg_memory.complete`), and a direct write one per
table, namespace and partition of its insert (`direct_markers`): a replica takes a part
whole, so one row of it, the witness, stands for the rest. A publication lane's sweep
deletes a marker once a confirm sees its row on every replica, an erasure deletes the
markers of the revisions it deletes, and a search's barrier reads them
(storage-authority.md, "Confirmed publication").

On one server there is no listing: an insert is visible at its acknowledgement, and no
marker is written. Boot refuses a replicated `loom.memory` with no cluster listing its
replicas (`require_listing`): a confirm through it would see one replica.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

from server.core.ch_writes import Partition, partition_of
from server.settings import settings

TABLE = "loom.memory_unconfirmed"


class Spec(NamedTuple):
    """How a table's witness is found: the columns that pick its rows after org and
    namespace, each with its ClickHouse type, and the column its ReplacingMergeTree keeps
    the newest by (None: a row has no version, so any copy of its key is the row)."""

    columns: tuple[tuple[str, str], ...]
    version: str | None


_IDENTITY = (("agent", "String"), ("user_id", "String"), ("session_id", "String"))
# Every table a marker may name: the two a delivery publishes for search, and those a
# direct write stamps (`write_stamps.direct_pairs`).
WITNESS: dict[str, Spec] = {
    "memory": Spec((*_IDENTITY, ("memory_key", "String")), "version"),
    "memory_embeddings": Spec((*_IDENTITY, ("memory_key", "String")), "version"),
    "shared": Spec((("memory_key", "String"),), "version"),
    "memory_chunks": Spec(
        (("session_id", "String"), ("chunk_index", "UInt32"), ("content_sha256", "String")),
        None,
    ),
    "memory_evidence": Spec((*_IDENTITY, ("evidence_id", "UUID")), None),
    "memory_records": Spec(
        (("schema_name", "String"), ("memory_key", "String"), ("record_id", "UUID")), "version"
    ),
    "session_summaries": Spec((*_IDENTITY, ("embedding_model", "String")), "version"),
}


class Marker(NamedTuple):
    """One unconfirmed marker: its witness's table, the witness's columns after org and
    namespace (`Spec.columns`) as text, and its version."""

    org: str
    namespace: str
    table: str
    witness: tuple[str, ...]
    version: int
    user_id: str = "-"


def witness_of(table: str, row: Mapping[str, Any]) -> tuple[str, ...]:
    """The witness columns of `row` in `table`, as text."""
    return tuple("" if row.get(col) is None else str(row[col]) for col, _ in WITNESS[table].columns)


def version_of(table: str, row: Mapping[str, Any]) -> int:
    column = WITNESS[table].version
    return 0 if column is None else int(row.get(column) or 0)


@dataclass(frozen=True)
class Listing:
    """The replicas a confirm asks: `cluster` lists them. `shared`: SharedMergeTree,
    where a sequential read sees every acknowledged insert. `partitions`: each witness
    table's partition, from its live partition key."""

    cluster: str
    replicas: int
    shared: bool
    partitions: Mapping[str, Partition | None]


class ListingMissing(RuntimeError):
    """A replicated `loom.memory` with no cluster listing its replicas: boot refuses."""


# This process's listing, read once (`listing`): a one-item list, empty before the read.
_listing: list[Listing | None] = []


async def read_listing(ch: Any) -> Listing | None:
    """The listing, from the live tables and `LOOM_CH_CLUSTER`; None on one server (a
    `loom.memory` that is not Replicated or Shared). ListingMissing for a replicated one
    whose cluster is unset, lists no host, or holds more than one shard (a replica of one
    shard never shows another's rows)."""
    tables = await ch.query_all(
        "SELECT name, engine, partition_key FROM system.tables "
        "WHERE database = currentDatabase() AND name IN {tables:Array(String)}",
        {"tables": list(WITNESS)},
    )
    engine = next((str(t["engine"]) for t in tables if t["name"] == "memory"), "")
    if not engine.startswith(("Replicated", "Shared")):
        return None
    cluster = settings.ch_cluster
    shards: list[Any] = []
    if cluster:
        rows = await ch.query_all(
            "SELECT shard_num FROM system.clusters WHERE cluster = {c:String}", {"c": cluster}
        )
        shards = [r["shard_num"] for r in rows]
    if not shards or len(set(shards)) > 1:
        raise ListingMissing(
            f"loom.memory is {engine}, and LOOM_CH_CLUSTER ({cluster or 'unset'}) "
            f"{'holds several shards' if shards else 'lists no replica'}: under the Postgres "
            "authority a write is published once every replica shows it, which needs a "
            "cluster of one shard listing every replica"
        )
    return Listing(
        cluster,
        len(shards),
        engine.startswith("Shared"),
        {str(t["name"]): partition_of(str(t["partition_key"])) for t in tables},
    )


async def listing(ch: Any = None) -> Listing | None:
    """This process's listing, read on first use (`read_listing`)."""
    if not _listing:
        from server.core.ch import get_client

        found = await read_listing(ch or get_client())
        if not _listing:  # another caller's read may have ended first
            _listing.append(found)
    return _listing[0]


async def require_listing(ch: Any) -> None:
    """At boot under the Postgres authority: read the listing, refusing a replicated
    ClickHouse that lists no replicas (ListingMissing)."""
    _listing.clear()
    await listing(ch)


def direct_markers(table: str, rows: Sequence[Mapping[str, Any]], found: Listing) -> list[Marker]:
    """The markers of a direct write of `rows` into `table` (`loom.<name>`): one per
    namespace and partition, witnessed by the row of the newest version in it, which is
    the one a part keeps of its key."""
    name = table.removeprefix("loom.")
    partition = found.partitions.get(name)
    groups: dict[tuple[Any, ...], list[Mapping[str, Any]]] = {}
    for r in rows:
        place = partition(r) if partition is not None else None
        groups.setdefault((str(r["org"]), str(r["namespace"]), place), []).append(r)
    markers = []
    for (org, namespace, _), group in groups.items():
        row = max(group, key=lambda r: version_of(name, r))
        markers.append(
            Marker(
                org,
                namespace,
                name,
                witness_of(name, row),
                version_of(name, row),
                str(row.get("user_id") or "-"),
            )
        )
    return markers


# The witnesses ($4) go as JSON text: a list of lists would bind as a 2-D array.
_INSERT = (
    f"INSERT INTO {TABLE} (org, namespace, tbl, witness, version, user_id) "
    "SELECT o, n, t, w::jsonb, v, u FROM unnest($1::text[], $2::text[], $3::text[], "
    "$4::text[], $5::bigint[], $6::text[]) AS k(o, n, t, w, v, u)"
)


async def insert(conn: Any, markers: Iterable[Marker]) -> None:
    """Insert `markers` on `conn`, in the caller's transaction."""
    rows = list(markers)
    if rows:
        await conn.execute(
            _INSERT,
            [m.org for m in rows],
            [m.namespace for m in rows],
            [m.table for m in rows],
            [json.dumps(list(m.witness)) for m in rows],
            [m.version for m in rows],
            [m.user_id for m in rows],
        )


class Stored(NamedTuple):
    """A marker as the sweep reads it: its id and age."""

    id: int
    marker: Marker
    age_s: float


async def oldest(limit: int) -> list[Stored]:
    """Up to `limit` markers, the oldest first."""
    from server.core import pg

    rows = await pg.fetch(
        "SELECT org, namespace, id, tbl, witness, version, user_id, "
        f"extract(epoch FROM now() - marked_at) AS age_s FROM {TABLE} "
        "ORDER BY marked_at LIMIT $1",
        limit,
    )
    return [
        Stored(
            int(r["id"]),
            Marker(
                r["org"],
                r["namespace"],
                r["tbl"],
                tuple(r["witness"]),
                int(r["version"]),
                r["user_id"],
            ),
            float(r["age_s"]),
        )
        for r in rows
    ]


async def delete(stored: Sequence[Stored]) -> None:
    from server.core import pg

    if stored:
        await pg.execute(
            f"DELETE FROM {TABLE} u USING unnest($1::text[], $2::text[], $3::bigint[]) AS "
            "k(org, namespace, id) WHERE (u.org, u.namespace, u.id) = (k.org, k.namespace, k.id)",
            [s.marker.org for s in stored],
            [s.marker.namespace for s in stored],
            [s.id for s in stored],
        )
