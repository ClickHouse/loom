"""The content directory under the Postgres authority (docs/architecture/content-directory.md).

With the creation hook registered (`content_placement.place_on_creation`,
server/core/namespace_creation.py), every content namespace, mirrors included, has one row
in `loom.content_namespaces`, made in the transaction that creates it (`place`): its numeric
`ns_id`, the content shards that hold its writer buckets, its state and its generation. Its
org has one row in `loom.content_orgs`, made with its first namespace, holding the numeric
`org_id` every shard key leads with. The shard registry names each content shard's kind,
warehouse and database (`register_shard`) and each warehouse's services
(`register_warehouse`): a shard's writes go to its database on the warehouse's writer
service (`writer_route`, `writer_client`) and its search statements to the warehouse's
read-only search service (`search_route`, `search_client`). This module is the only writer
of those tables (tests/unit/test_content_directory.py checks it, and pins each caller's
role).

Ids are unique in the fleet: the cell's number (`LOOM_CELL_NUMBER`) in the high bits and the
cell's sequence in the low 48, never reused. A row changes only with its namespace's
placement: creation, a move, a split, a change of writer buckets, a drop or a restore; never
with a write. Each change of an existing row bumps the org's `content_directory` cache
generation in its own transaction (`Writing`), announced once it commits; a creation bumps
nothing, since no process caches a name that has no row. A registry change bumps the
`content_registry` generation of org ''.

Each process caches the rows it found, per org, and the registry whole, kept as the grant
cache keeps its rows: a web process hears a generation's change on its listen session and
still reads the generation itself once `acl_watermark_max_stale_seconds` passed, since a
notice can be lost; a process with no listener, the workers child or the CLI, reads it at
most every `acl_watermark_poll_seconds`. With no good read within the stale bound, nothing
cached is served and each call reads Postgres. A failed read refuses the call (503
POSTGRES_UNAVAILABLE).

ClickHouse-only and Loom Lite never call this module: the server registers no creation hook,
so no namespace gets a row until a deployment's switch to content shards registers
`place_on_creation`, and every other caller branches on `pg.enabled()`.
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from server.core import (
    ch,
    content_keys,
    content_load,
    grant_cache,
    leases,
    naming,
    pg,
    pg_generations,
)
from server.core.errors import BackendUnavailableError, ErasureRunningError, NamespaceRestoring
from server.core.listed_names import NAME_NOT_SHOWN, quoted_name, quoted_scope
from server.core.logging_config import log_value
from server.core.read_envelope import LegCoverage
from server.core.ttl_cache import TtlCache
from server.settings import settings

log = logging.getLogger(__name__)

# The cache generations: an org's directory rows, and the registry (on org '').
KIND = "content_directory"
REGISTRY_KIND = "content_registry"
# The leases this module takes (the fault gate's census reads it): none. It inserts and
# deletes the released writer lease rows that a namespace's writers take.
LEASE_KINDS: tuple[str, ...] = ()

STATES = ("active", "moving", "restoring", "dropping")
# Left out of every read and named in `coverage`: rows on the shard may be masked or partly
# copied back.
LEFT_OUT_STATES = frozenset({"restoring", "dropping"})
SHARD_KINDS = ("pooled", "dedicated")
# A shard a whole shard's restore replaced: no namespace is placed on it, and no pass, backup
# or check reaches it again (`serving_shards`).
REPLACED = "replaced"

# The low bits of an id hold the cell's sequence; the cell's number sits above them.
ID_BITS = 48
_ORG_IDS = "loom.content_org_ids"
_NS_IDS = "loom.content_ns_ids"
# Writer buckets: at most 16 for a namespace on one shard; for one spread over shards, a
# multiple of its shard count with at most 64 on any one shard, which each bucket's range
# of access-group indexes needs (`access_groups.BUCKET_RANGES`), and no cap on the total.
ONE_SHARD_BUCKETS = 16
SHARD_BUCKETS = 64
WRITER_LEASE = "content-writer"
_DATABASE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


class ShardRefused(ValueError):
    """A shard a placement, a move or a restore names is not one it may use, or a
    registration the registry refuses."""


class NamespaceNotPlaced(RuntimeError):
    """A created content namespace has no directory row, or its shard no placement row past
    its first generation: only a bug causes it."""


@dataclass(frozen=True)
class ShardRange:
    """Writer buckets `first` to `last` of a namespace, held by `shard`."""

    first: int
    last: int
    shard: int


@dataclass(frozen=True)
class Entry:
    """One directory row."""

    org: str
    namespace: str
    org_id: int
    ns_id: int
    shards: tuple[ShardRange, ...]
    state: str
    generation: int
    writer_buckets: int
    target: tuple[ShardRange, ...] = ()
    # Its change of embedding model (server/knowledge/app/model_switch.py): the serving
    # model first, then the one it switches to, and the models whose space is being deleted.
    models: tuple[str, ...] = ()
    retired: tuple[str, ...] = ()

    def shard_of_bucket(self, bucket: int) -> int:
        for r in self.shards:
            if r.first <= bucket <= r.last:
                return r.shard
        raise NamespaceNotPlaced("a writer bucket is in no shard entry of its namespace")

    def shard_of(self, doc_key: bytes) -> int:
        """The shard that holds the document whose shard key is `doc_key` (`doc_bucket`)."""
        return self.shard_of_bucket(doc_bucket(doc_key, self.writer_buckets))

    def shard_ids(self) -> tuple[int, ...]:
        return tuple(dict.fromkeys(r.shard for r in self.shards))

    def placed_like(self, other: Entry) -> bool:
        """Whether `other` has this row's ids, bucket count, shard entries and generation:
        a flip, a renumbering, a change of bucket count and a restore each change one."""
        return (self.ns_id, self.writer_buckets, self.shards, self.generation) == (
            other.ns_id,
            other.writer_buckets,
            other.shards,
            other.generation,
        )

    def buckets_on(self, shard: int) -> list[int]:
        """The writer buckets whose documents `shard` holds."""
        return [b for r in self.shards if r.shard == shard for b in range(r.first, r.last + 1)]

    def owned(self, shard: int) -> tuple[int, int] | None:
        """The first 8 bytes of the document keys whose bucket `shard` holds, as the least
        and the greatest (`bucket_keys`), for a namespace spread over shards; None for one
        on a single shard, which owns every key, or on none of `shard`. Between a split's
        flip and its drop the source copy keeps the moved buckets' rows as they were at the
        flip (only an erasure's heads and a hold's kept keys reach it after): no read of it
        serves them, and only the shard that owns a document decides by its heads."""
        found = [r for r in self.shards if r.shard == shard]
        if len(self.shards) == 1 or not found:
            return None
        return bucket_keys(found[0].first, found[-1].last, self.writer_buckets)

    def lease_names(self) -> list[str]:
        return writer_leases(self.org_id, self.ns_id, self.writer_buckets)

    def quoted(self) -> str:
        """The namespace as a refusal names it: `<org>/<namespace>` as one quoted name
        (`quoted_scope`). A pair that cannot be listed is written `(name not shown)` with
        the row's ids after it, which tell the namespace from every other."""
        scope = quoted_scope(self.org, self.namespace)
        if scope != NAME_NOT_SHOWN:
            return scope
        return f"{scope} with (org_id, ns_id) ({self.org_id}, {self.ns_id})"


@dataclass(frozen=True)
class Warehouse:
    """A content warehouse and the endpoints (`host:port`) of its two services
    (docs/architecture/content-directory.md#warehouse-services): `writer`, a read-write
    service that takes every insert, merge, masking pass, compaction and mutation of its
    shards, and `search`, a read-only service that takes every search statement and merges
    nothing, and the least and the most replicas its autoscaling is set to, a record no
    process reads. A single-service warehouse names one endpoint in both: that service
    merges and takes every search. `cloud_service` is the ClickHouse Cloud service whose
    backups hold the warehouse's storage, '' for a warehouse whose shards Loom backs up
    (docs/architecture/content-shards.md#backups). `writer_replicas` is how many replicas
    the writer service runs, which the compaction pass waits for
    (docs/architecture/content-shards.md#with-a-writer-replica-down)."""

    name: str
    writer: str
    search: str
    search_replicas: tuple[int, int] = (1, 1)
    cloud_service: str = ""
    writer_replicas: int = 1


@dataclass(frozen=True)
class Shard:
    shard: int
    kind: str
    org: str  # '' for a pooled shard
    warehouse: str
    database: str
    state: str
    target_bytes: int


def left_out_coverage(names: Sequence[str], leg: str = "knowledge") -> LegCoverage | None:
    """The read's coverage entry for the namespaces `names` left out, or None for none.
    Their names only: the caller reads each of them (`resolve`)."""
    if not names:
        return None
    return LegCoverage(
        leg=leg, state="partial", reason="namespace_unavailable", namespaces=list(names)
    )


@dataclass(frozen=True)
class Resolution:
    """What `resolve` found: the readable namespaces' rows by name, the namespaces left out
    of the read, by name, and of those the ones an erasure is dropping."""

    placed: Mapping[str, Entry]
    left_out: tuple[str, ...] = ()
    dropping: tuple[str, ...] = ()

    def coverage(self, leg: str = "knowledge") -> LegCoverage | None:
        return left_out_coverage(self.left_out, leg)


def doc_bucket(doc_key: bytes, writer_buckets: int) -> int:
    """The writer bucket of the document whose shard key is `doc_key` (`heads.doc_key`, the
    16 bytes of `content_seal.doc_address`), from its first 8 bytes, big-endian: buckets are
    equal ranges of them, so doubling the count splits each range in two. A document's
    writer and its readers place it by this alone."""
    return int.from_bytes(doc_key[:8], "big") * writer_buckets >> 64


def writer_leases(org_id: int, ns_id: int, writer_buckets: int) -> list[str]:
    return [f"{WRITER_LEASE}:{org_id}:{ns_id}:{b}" for b in range(writer_buckets)]


def one_entry(shard: int, writer_buckets: int) -> tuple[ShardRange, ...]:
    return (ShardRange(0, writer_buckets - 1, shard),)


def bucket_keys(first: int, last: int, writer_buckets: int) -> tuple[int, int]:
    """The least and the greatest first 8 bytes, big-endian, of a document key in writer
    buckets `first` to `last` of `writer_buckets` (`doc_bucket`)."""
    lo = -((-first << 64) // writer_buckets)
    hi = -((-(last + 1) << 64) // writer_buckets) - 1
    return lo, hi


def owned_keys(entries: Iterable[Entry], shard: int) -> dict[int, tuple[int, int]]:
    """The key range `shard` owns of each of `entries` spread over shards, by `ns_id`
    (`Entry.owned`): a read of the shard keeps those namespaces' rows in it."""
    return {e.ns_id: found for e in entries if (found := e.owned(shard)) is not None}


def merged(ranges: Iterable[ShardRange]) -> tuple[ShardRange, ...]:
    """`ranges` with each run of neighbours on one shard joined into one entry."""
    out: list[ShardRange] = []
    for r in ranges:
        if out and out[-1].shard == r.shard and out[-1].last + 1 == r.first:
            out[-1] = ShardRange(out[-1].first, r.last, r.shard)
        else:
            out.append(r)
    return tuple(out)


def check_ranges(ranges: Sequence[ShardRange], writer_buckets: int) -> None:
    """Refuse a shard list that does not cover buckets 0 to `writer_buckets - 1` once, in
    order, one contiguous entry a shard, or a bucket count it cannot take: 1 to 16 on one
    shard; spread over shards, a multiple of their count with at most 64 on any one."""
    following = 0
    for r in ranges:
        if r.first != following or r.last < r.first:
            raise ShardRefused("the shard entries must cover the writer buckets once, in order")
        following = r.last + 1
    if following != writer_buckets:
        raise ShardRefused("the shard entries must cover every writer bucket")
    shards = len({r.shard for r in ranges})
    if shards != len(ranges):
        raise ShardRefused("a shard holds one contiguous range of a namespace's buckets")
    if shards == 1 and writer_buckets > ONE_SHARD_BUCKETS:
        raise ShardRefused(f"a namespace on one shard takes 1 to {ONE_SHARD_BUCKETS} buckets")
    if shards > 1 and writer_buckets % shards:
        raise ShardRefused(f"a namespace on {shards} shards takes a multiple of {shards} buckets")
    if any(r.last - r.first >= SHARD_BUCKETS for r in ranges):
        raise ShardRefused(f"a shard holds at most {SHARD_BUCKETS} of a namespace's buckets")


def moved_ranges(entry: Entry, first: int, last: int, target: int) -> tuple[ShardRange, ...]:
    """`entry`'s shard entries once its writer buckets `first` to `last` move to shard
    `target`: the buckets one entry holds, at its start or its end or all of it, so the
    shard it leaves keeps one contiguous range. ShardRefused for other buckets, a target
    that holds some of the namespace, or a list `check_ranges` refuses."""
    if target in entry.shard_ids():
        raise ShardRefused("the namespace is on that shard already")
    held = [r for r in entry.shards if r.first <= first and last <= r.last]
    if first > last or not held:
        raise ShardRefused("the buckets to move must lie in one shard's entry")
    [r] = held
    if r.first != first and r.last != last:
        raise ShardRefused("the buckets to move must start or end their shard's entry")
    out: list[ShardRange] = []
    for e in entry.shards:
        if e != r:
            out.append(e)
            continue
        if first > e.first:
            out.append(ShardRange(e.first, first - 1, e.shard))
        out.append(ShardRange(first, last, target))
        if last < e.last:
            out.append(ShardRange(last + 1, e.last, e.shard))
    ranges = merged(out)
    check_ranges(ranges, entry.writer_buckets)
    return ranges


def bucket_change(entry: Entry, count: int) -> tuple[ShardRange, ...]:
    """`entry`'s shard entries for `count` writer buckets over the same document keys, so
    no document changes shard: each entry's first and last key must fall on a bucket edge
    of both counts. ShardRefused for a namespace that is not `active` (a move's target
    holds the old count), its own count, or a count its entries cannot take."""
    if entry.state != "active":
        raise ShardRefused(f"a {entry.state} namespace keeps its writer-bucket count")
    old = entry.writer_buckets
    if count == old:
        raise ShardRefused(f"the namespace has {count} writer buckets already")
    ranges: list[ShardRange] = []
    for r in entry.shards:
        first, end = r.first * count, (r.last + 1) * count
        if first % old or end % old:
            raise ShardRefused(f"{count} writer buckets would move documents between shards")
        ranges.append(ShardRange(first // old, end // old - 1, r.shard))
    check_ranges(ranges, count)
    return tuple(ranges)


def _ranges_json(ranges: Iterable[ShardRange]) -> list[dict[str, int]]:
    return [{"first": r.first, "last": r.last, "shard": r.shard} for r in ranges]


def _ranges(value: Any) -> tuple[ShardRange, ...]:
    return tuple(ShardRange(int(r["first"]), int(r["last"]), int(r["shard"])) for r in value)


# -- routing to a shard -------------------------------------------------------------------


def _parsed_endpoint(name: str) -> tuple[str, int] | None:
    """`name` as (host, port), or None when it is not `host:port`."""
    host, sep, port = name.rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        return None
    return host, int(port)


def _host_port(endpoint: str) -> tuple[str, int]:
    """`endpoint` as (host, port). BackendUnavailableError for one that is not `host:port`,
    which only a registry row edited by hand holds (`check_warehouse`): a statement routed
    there fails as one sent to a service that does not answer does, but the error's cause, a
    ShardRefused, tells a step that waits for such a service (`ch_errors.shard_cause`) that
    this one will not answer later either."""
    found = _parsed_endpoint(endpoint)
    if found is None:
        raise BackendUnavailableError(
            "a content warehouse service has no host:port endpoint"
        ) from ShardRefused(
            f"the registry names service endpoint {quoted_name(endpoint)}, which "
            "register_warehouse refuses: it is not host:port"
        )
    return found


def _route(shard: Shard, endpoint: str) -> tuple[str, int, str]:
    return (*_host_port(endpoint), shard.database)


def writer_route(shard: Shard, warehouse: Warehouse) -> tuple[str, int, str]:
    """Where a shard's writes go: its database on its warehouse's writer service, as (host,
    port, database). Every insert, deletion, masking pass, compaction, mutation and schema
    change, and every read a write or a placement decides by."""
    return _route(shard, warehouse.writer)


def search_route(shard: Shard, warehouse: Warehouse) -> tuple[str, int, str]:
    """Where a shard's search statements go: its database on its warehouse's search
    service, as (host, port, database)."""
    return _route(shard, warehouse.search)


async def writer_client(shard_id: int) -> ch.ContentShardClient:
    """The connected client of shard `shard_id` on its warehouse's writer service."""
    shard = await get_shard(shard_id)
    warehouse = await get_warehouse(shard.warehouse)
    return await ch.content_shard_client(*writer_route(shard, warehouse))


async def warehouse_client(name: str, database: str = "default") -> ch.ContentShardClient:
    """The client of `database` on warehouse `name`'s writer service: a restore's reach to
    a service before it names a shard, to restore a database into it or drop one."""
    warehouse = await get_warehouse(name)
    return await ch.content_shard_client(*_host_port(warehouse.writer), database)


async def service_clients(warehouse: Warehouse) -> list[ch.ContentShardClient]:
    """A client of each distinct service of `warehouse`, its writer's first, on its
    `default` database: an org deletion's reach to the services of a dedicated warehouse
    whose databases it dropped."""
    return [await endpoint_client(e) for e in dict.fromkeys((warehouse.writer, warehouse.search))]


async def endpoint_client(endpoint: str) -> ch.ContentShardClient:
    """A client of the service at `endpoint` (`host:port`) on its `default` database."""
    return await ch.content_shard_client(*_host_port(endpoint), "default")


async def search_client(shard_id: int) -> ch.ContentShardClient:
    """The connected client of shard `shard_id` on its warehouse's search service."""
    shard = await get_shard(shard_id)
    warehouse = await get_warehouse(shard.warehouse)
    return await ch.content_shard_client(*search_route(shard, warehouse))


# Any `placement` row, whatever its state or org, of ids a placement would issue: a rewound
# sequence draws ids a shard already holds, `dropped` ones included.
_HELD = (
    "SELECT count() AS n FROM placement "
    "WHERE ns_id IN {ns_ids:Array(UInt64)} OR org_id = {org_id:UInt64}"
)


async def held(c: ch.ContentShardClient, org_id: int, ns_ids: Sequence[int]) -> bool:
    """Whether the shard behind client `c` holds a `placement` row of any of `ns_ids`, or of
    `org_id` (0 for none)."""
    found = await c.query_all(_HELD, {"org_id": org_id, "ns_ids": list(ns_ids)})
    return bool(found and int(found[0]["n"]))


# -- writes -------------------------------------------------------------------------------


@dataclass
class Writing:
    """One transaction's directory writes: its connection, and the notices to send once it
    commits."""

    conn: Any
    notices: list[str] = field(default_factory=list)

    async def bump(self, org: str, kind: str = KIND) -> None:
        self.notices += await pg_generations.bump(self.conn, org, [kind])


@asynccontextmanager
async def writing() -> AsyncIterator[Writing]:
    """A Postgres transaction for directory writes, whose notices go out once it commits."""
    async with pg.transaction() as conn:
        w = Writing(conn)
        yield w
    await pg_generations.notify(w.notices)


def check_warehouse(
    name: str, writer: str, search: str, search_replicas: tuple[int, int] = (1, 1)
) -> None:
    """Refuse a warehouse `register_warehouse` refuses: no name, a service endpoint not
    `host:port`, or search replicas not at least 1 with the most no fewer."""
    if not name:
        raise ShardRefused("a warehouse needs a name")
    if not (_parsed_endpoint(writer) and _parsed_endpoint(search)):
        raise ShardRefused("a warehouse service's endpoint is host:port")
    least, most = search_replicas
    if not 1 <= least <= most:
        raise ShardRefused("a search service's replicas are at least 1, the most no fewer")


async def register_warehouse(
    w: Writing,
    name: str,
    writer: str,
    search: str,
    *,
    search_replicas: tuple[int, int] = (1, 1),
    cloud_service: str = "",
) -> Warehouse:
    """Register warehouse `name` with the endpoints (`host:port`) of its writer service,
    `writer`, and its read-only search service, `search`, and records the least and the
    most replicas the search service's autoscaling is set to. A single-service warehouse
    names its one endpoint in both, and its one service's replicas. `cloud_service` names
    the ClickHouse Cloud service whose backups hold the warehouse; without one, Loom backs
    up its shards."""
    check_warehouse(name, writer, search, search_replicas)
    least, most = search_replicas
    await w.conn.execute(
        "INSERT INTO loom.content_warehouses "
        "(warehouse, services, search_replicas_min, search_replicas_max, cloud_service) "
        "VALUES ($1, $2, $3, $4, $5)",
        name,
        [writer, search],
        least,
        most,
        cloud_service,
    )
    await w.bump("", REGISTRY_KIND)
    return Warehouse(name, writer, search, (least, most), cloud_service)


async def set_writer_replicas(w: Writing, name: str, replicas: int) -> None:
    """Record that registered warehouse `name`'s writer service runs `replicas` replicas.
    ShardRefused for fewer than 1 or a warehouse not registered."""
    if replicas < 1:
        raise ShardRefused("a writer service runs at least 1 replica")
    found = await w.conn.fetchval(
        "UPDATE loom.content_warehouses SET writer_replicas = $2 WHERE warehouse = $1 "
        "RETURNING warehouse",
        name,
        replicas,
    )
    if found is None:
        raise ShardRefused(f"warehouse {name} is not registered")
    await w.bump("", REGISTRY_KIND)


def check_shard(
    kind: str,
    org: str,
    database: str,
    target_bytes: int,
    others: Iterable[tuple[str, str, str]],
) -> None:
    """Refuse a shard `register_shard` refuses, beside `others`, the (kind, org, database)
    of each shard its warehouse holds: a kind not in `SHARD_KINDS`, a dedicated shard with
    no org or a pooled one with an org, a database name not of a-z, 0-9 and '_', no target
    size, a database the warehouse holds already, or a warehouse of the other kind or of
    another org's dedicated shards."""
    if kind not in SHARD_KINDS:
        raise ShardRefused(f"a shard is one of {', '.join(SHARD_KINDS)}")
    if (kind == "dedicated") != bool(org):
        raise ShardRefused("a dedicated shard names its one org, and a pooled one names none")
    if not _DATABASE.match(database) or target_bytes <= 0:
        raise ShardRefused("a shard needs a database name of a-z, 0-9, '_' and a target size")
    for other_kind, other_org, other_database in others:
        if other_database == database:
            raise ShardRefused("the warehouse already holds a shard in that database")
        if other_kind != kind:
            raise ShardRefused("a warehouse holds pooled or dedicated shards, never both")
        if kind == "dedicated" and other_org != org:
            raise ShardRefused("the warehouse holds another org's dedicated shards")


def issued_here(shard_id: int) -> bool:
    """Whether `shard_id` carries this cell's number: this cell's own sequence drew it."""
    return shard_id >> ID_BITS == settings.cell_number


def check_shard_id(shard_id: int) -> None:
    """Refuse an id another cell gave a shard (`register_shard`'s `shard_id`) that carries
    this cell's number: this cell's own sequence draws those."""
    if issued_here(shard_id):
        raise ShardRefused(
            f"shard {shard_id} carries this cell's number: --shard names the id another "
            "cell gave a shard"
        )


async def register_shard(
    w: Writing,
    kind: str,
    org: str,
    warehouse: str,
    database: str,
    target_bytes: int,
    *,
    shard_id: int = 0,
) -> int:
    """Register a content shard, database `database` of registered warehouse `warehouse`:
    `pooled` with no org, or `dedicated` to its one `org`. A warehouse holds pooled shards or
    one org's dedicated shards, never both, and each of its shards has a database of its own.
    A new shard's id carries this cell's number above its sequence, as an org's id does, so
    one id names one shard in the fleet; `shard_id` registers a shard another cell
    registered under the id it gave it, which an org moving between the two cells needs
    (docs/architecture/cells.md#content-shards). The shard's id."""
    registered = await w.conn.fetchval(
        "SELECT true FROM loom.content_warehouses WHERE warehouse = $1 FOR UPDATE", warehouse
    )
    if not registered:
        raise ShardRefused("the warehouse is not registered")
    others = await w.conn.fetch(
        "SELECT kind, org, database FROM loom.content_shards WHERE warehouse = $1", warehouse
    )
    places = [(r["kind"], r["org"], r["database"]) for r in others]
    check_shard(kind, org, database, target_bytes, places)
    if shard_id:
        check_shard_id(shard_id)
    else:
        [shard_id] = await _draw(w.conn, "loom.content_shard_ids", 1)
    # A drawn id too: a rewound sequence draws one again.
    if await w.conn.fetchval("SELECT true FROM loom.content_shards WHERE shard = $1", shard_id):
        raise ShardRefused(f"shard {shard_id} is registered here already")
    await w.conn.execute(
        "INSERT INTO loom.content_shards (org, shard, kind, warehouse, database, target_bytes) "
        "VALUES ($1, $2, $3, $4, $5, $6)",
        org,
        shard_id,
        kind,
        warehouse,
        database,
        target_bytes,
    )
    await w.bump("", REGISTRY_KIND)
    return shard_id


_SHARD_COLUMNS = "shard, kind, org, warehouse, database, state, target_bytes"
_WAREHOUSE_COLUMNS = (
    "warehouse, services, search_replicas_min, search_replicas_max, cloud_service, writer_replicas"
)


def _shard(row: Mapping[str, Any]) -> Shard:
    return Shard(
        int(row["shard"]),
        str(row["kind"]),
        str(row["org"]),
        str(row["warehouse"]),
        str(row["database"]),
        str(row["state"]),
        int(row["target_bytes"]),
    )


async def _registered_shard(conn: Any, shard_id: int) -> Shard:
    row = await conn.fetchrow(
        f"SELECT {_SHARD_COLUMNS} FROM loom.content_shards WHERE shard = $1", shard_id
    )
    if row is None:
        raise ShardRefused("the shard is not registered")
    return _shard(row)


def check_shard_for(shard: Shard, org: str) -> None:
    """Refuse `shard` as a placement or a move target for a namespace of `org`: another
    org's dedicated shard, or one that takes no new namespace."""
    if shard.kind == "dedicated" and shard.org != org:
        raise ShardRefused("the shard is dedicated to another org")
    if shard.state != "active":
        raise ShardRefused("the shard takes no new namespace")


async def _pick(
    conn: Any, org: str, named: int | None, *, other_than: Collection[int] = ()
) -> Shard:
    """The shard a new namespace of `org` goes to: `named` when given, else of the org's
    dedicated shards, or of the pooled ones when it has none, one drawn by free capacity
    (`content_load.by_free_capacity`), by the totals the metering worker recorded on their
    rows, never one of `other_than`. Never another org's dedicated shard."""
    if named is not None:
        shard = await _registered_shard(conn, named)
        check_shard_for(shard, org)
        return shard
    rows = await conn.fetch(
        f"SELECT {_SHARD_COLUMNS}, {_LOAD_COLUMNS} FROM loom.content_shards "
        "WHERE state = 'active' AND (org = $1 OR kind = 'pooled') "
        "AND NOT shard = ANY($2::bigint[]) ORDER BY shard",
        org,
        sorted(other_than),
    )
    shards = [(_shard(r), _load(r)) for r in rows]
    candidates = [c for c in shards if c[0].kind == "dedicated"] or shards
    if not candidates:
        raise ShardRefused(
            "no other active content shard takes the namespace"
            if other_than
            else "no active content shard is registered"
        )
    return content_load.by_free_capacity([(s, s.target_bytes, load) for s, load in candidates])


async def has_pooled_shard() -> bool:
    """Whether an active pooled shard is registered: the boot's check that a new namespace
    of an org with no dedicated shard has a shard to go to."""
    return bool(
        await pg.fetchval(
            "SELECT true FROM loom.content_shards WHERE kind = 'pooled' AND state = 'active' "
            "LIMIT 1"
        )
    )


async def read_shard(shard_id: int) -> Shard:
    """Shard `shard_id`'s row read from Postgres and not the cache: a move's read of whether
    a restore replaced its target."""
    async with pg.connection() as conn:
        return await _registered_shard(conn, shard_id)


async def pick_shard(org: str, *, other_than: Collection[int]) -> int:
    """The shard a move of a namespace of `org` goes to when the operator names none: the
    one a new namespace of `org` would go to, of the shards but `other_than`, those that
    hold the namespace (`_pick`)."""
    async with pg.connection() as conn:
        return (await _pick(conn, org, None, other_than=other_than)).shard


_LOAD_COLUMNS = "metered_hour, stored_bytes, written_bytes, search_cpu_us"


def _load(row: Mapping[str, Any]) -> content_load.Load | None:
    if row["metered_hour"] is None:
        return None
    return content_load.Load(
        row["metered_hour"],
        int(row["stored_bytes"]),
        int(row["written_bytes"]),
        int(row["search_cpu_us"]),
    )


async def record_load(shard_id: int, load: content_load.Load) -> None:
    """Record `load` as shard `shard_id`'s totals, which placement reads; an older hour's
    never replaces a newer one's. The registry carries no totals, so its generation stays."""
    await pg.execute_in_transaction(
        "UPDATE loom.content_shards SET metered_hour = $2, stored_bytes = $3, "
        "written_bytes = $4, search_cpu_us = $5 "
        "WHERE shard = $1 AND (metered_hour IS NULL OR metered_hour <= $2)",
        shard_id,
        load.hour,
        load.stored_bytes,
        load.written_bytes,
        load.search_cpu_us,
    )


async def loads() -> dict[int, content_load.Load]:
    """Each metered shard's recorded totals, by shard."""
    rows = await pg.fetch(f"SELECT shard, {_LOAD_COLUMNS} FROM loom.content_shards")
    return {int(r["shard"]): load for r in rows if (load := _load(r)) is not None}


async def _draw(conn: Any, sequence: str, count: int) -> list[int]:
    """`count` fresh ids from `sequence`, each with this cell's number above the sequence's
    value. A cell behind a router (LOOM_CELL) issues none with number 0: two cells left at 0
    would issue the same ids."""
    if settings.cell and not settings.cell_number:
        raise RuntimeError(
            "LOOM_CELL is set and LOOM_CELL_NUMBER is not: a cell issues content ids only "
            "under its own number, unique among the fleet's cells"
        )
    drawn = await conn.fetchval(
        f"SELECT array_agg(($1::bigint << {ID_BITS}) | nextval('{sequence}')) "
        "FROM generate_series(1, $2)",
        settings.cell_number,
        count,
    )
    return [int(i) for i in drawn]


async def _org_id(conn: Any, org: str) -> tuple[int, bool]:
    """`org`'s numeric id, drawn for an org with none, which also gets its speaker key; and
    whether it was drawn now."""
    found = await conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org)
    if found is not None:
        return int(found), False
    [drawn] = await _draw(conn, _ORG_IDS, 1)
    inserted = await conn.fetchval(
        "INSERT INTO loom.content_orgs (org, org_id) VALUES ($1, $2) "
        "ON CONFLICT (org) DO NOTHING RETURNING org_id",
        org,
        drawn,
    )
    if inserted is not None:
        await content_keys.make_speaker_key(conn, org)
        return drawn, True
    # Another transaction drew it first and has committed: its row stands.
    return int(
        await conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org)
    ), False


async def writer_on(conn: Any, shard: Shard) -> ch.ContentShardClient:
    """The client of `shard`'s writer service, its warehouse's row read on `conn`: in the
    caller's transaction, or at a cell whose registry this process does not cache."""
    row = await conn.fetchrow(
        f"SELECT {_WAREHOUSE_COLUMNS} FROM loom.content_warehouses WHERE warehouse = $1",
        shard.warehouse,
    )
    if row is None:
        raise NamespaceNotPlaced("a content shard names a warehouse not registered")
    return await ch.content_shard_client(*writer_route(shard, _warehouse(row)))


async def _refuse_held(conn: Any, shard: Shard, org_id: int, ns_ids: Sequence[int]) -> None:
    """Refuse ids `shard`'s `placement` already holds, which a rewound sequence would issue
    again. The warehouse's row is read in the caller's transaction `conn`, and the shard on
    its writer service, since the check decides a placement."""
    c = await writer_on(conn, shard)
    if await held(c, org_id, ns_ids):
        raise ShardRefused("the shard already holds an id this cell issued again")


_INSERT_ROW = (
    "INSERT INTO loom.content_namespaces (org, namespace, ns_id, shard, writer_buckets, models) "
    "VALUES ($1, $2, $3, $4, 1, $5) ON CONFLICT (org, namespace) DO NOTHING RETURNING ns_id"
)


async def place(
    conn: Any,
    org: str,
    namespaces: Sequence[str],
    *,
    shard: int | None = None,
    models: Sequence[str] = (),
) -> list[Entry]:
    """Make the directory row of each of `namespaces` of `org` that has none, in the
    transaction `conn` that creates them: a fresh `ns_id` (and `org_id` for an org with
    none), on `shard` or the shard `_pick` chooses, one writer bucket, `models` or else the
    content model (`settings.content_model()`), and each bucket's lease row, released.
    The rows made; their `placement` rows go in once the transaction commits
    (`content_placement.insert_placement`).

    It refuses ids the chosen shard's `placement` already holds, which a rewound sequence
    would issue again. That check reads the shard inside the creating transaction, so while
    the shard does not answer a creation answers 503 and writes nothing."""
    names = sorted(set(namespaces))
    have = {
        str(r["namespace"])
        for r in await conn.fetch(
            "SELECT namespace FROM loom.content_namespaces "
            "WHERE org = $1 AND namespace = ANY($2::text[])",
            org,
            names,
        )
    }
    new = [n for n in names if n not in have]
    if not new:
        return []
    models = tuple(models) or (settings.content_model(),)
    org_id, drawn = await _org_id(conn, org)
    target = await _pick(conn, org, shard)
    ns_ids = await _draw(conn, _NS_IDS, len(new))
    await _refuse_held(conn, target, org_id if drawn else 0, ns_ids)
    ranges = one_entry(target.shard, 1)
    made: list[Entry] = []
    for namespace, ns_id in zip(new, ns_ids, strict=True):
        row = (org, namespace, ns_id, _ranges_json(ranges), list(models))
        if await conn.fetchval(_INSERT_ROW, *row):
            made.append(Entry(org, namespace, org_id, ns_id, ranges, "active", 1, 1, (), models))
    if made:
        await leases.insert_released(conn, [n for e in made for n in e.lease_names()])
    return made


_ENTRY_COLUMNS = (
    "namespace, ns_id, shard, target, state, generation, writer_buckets, models, retired"
)


async def _locked_row(conn: Any, org: str, namespace: str) -> Mapping[str, Any] | None:
    row: Mapping[str, Any] | None = await conn.fetchrow(
        f"SELECT {_ENTRY_COLUMNS} FROM loom.content_namespaces "
        "WHERE org = $1 AND namespace = $2 FOR UPDATE",
        org,
        namespace,
    )
    return row


async def _row_for_update(conn: Any, org: str, namespace: str) -> Mapping[str, Any]:
    row = await _locked_row(conn, org, namespace)
    if row is None:
        raise NamespaceNotPlaced("a content namespace has no directory row")
    return row


async def set_state(
    w: Writing,
    org: str,
    namespace: str,
    state: str,
    *,
    target: Sequence[ShardRange] = (),
) -> Entry:
    """Set a namespace's state: `moving` with its move's `target` entries, or `active`,
    `restoring` or `dropping`, which clear them. A target covers the namespace's writer
    buckets within their bound, on shards that may take it (`check_shard_for`). The row as
    written."""
    if state not in STATES or (state == "moving") != bool(target):
        raise ShardRefused("a moving row names its target entries, and no other row does")
    row = await _row_for_update(w.conn, org, namespace)
    if target:
        check_ranges(target, int(row["writer_buckets"]))
        for shard_id in dict.fromkeys(r.shard for r in target):
            check_shard_for(await _registered_shard(w.conn, shard_id), org)
    row = await w.conn.fetchrow(
        f"UPDATE loom.content_namespaces SET state = $3, target = $4, version = version + 1 "
        f"WHERE org = $1 AND namespace = $2 RETURNING {_ENTRY_COLUMNS}",
        org,
        namespace,
        state,
        _ranges_json(target),
    )
    await w.bump(org)
    return await _entry_of(w.conn, org, row)


def _same_place(row: Mapping[str, Any], entry: Entry, state: str) -> bool:
    """Whether the locked `row` is still placed like `entry` (`Entry.placed_like`), in
    `state`."""
    return str(row["state"]) == state and _entry(entry.org, entry.org_id, row).placed_like(entry)


async def start_move(w: Writing, entry: Entry, target: int, first: int, last: int) -> Entry:
    """A namespace move's first step (docs/architecture/content-shards.md
    #moving-a-namespace): `entry`'s row `moving`, its writer buckets `first` to `last`
    targeted at shard `target` (`moved_ranges`), which may take the namespace
    (`check_shard_for`) and holds none of its buckets: all of them, or a split's range.
    ShardRefused when the row is not `active` at `entry`'s ids, bucket count, shards and
    generation, a change of bucket count, a restore, a drop or another move having come
    first, or is in a namespace erasure's key step (`begin_key_step`). The row as
    written."""
    row = await _row_for_update(w.conn, entry.org, entry.namespace)
    if not _same_place(row, entry, "active"):
        raise ShardRefused("the namespace changed or is not active: read it again")
    if await w.conn.fetchval(
        "SELECT key_step FROM loom.content_namespaces WHERE org = $1 AND namespace = $2",
        entry.org,
        entry.namespace,
    ):
        raise ShardRefused("an erasure of the namespace is running: retry after it")
    target_ranges = moved_ranges(entry, first, last, target)
    return await set_state(w, entry.org, entry.namespace, "moving", target=target_ranges)


async def lock_shard(conn: Any, shard_id: int) -> None:
    """Lock shard `shard_id`'s row until the transaction of `conn` ends: a restore writes
    its run's row under it (`content_restores.start_run`). A move's flip onto the shard, a
    move's claim of the drop of its source copy once it flipped onto the shard, and a
    restore's set-back of a namespace onto its source copy there, read the row under a
    share lock (`_check_move_target`, `restore_runs_on`, `check_set_back`): each commits
    before the run's row, which the run then finds, or finds the run, which the flip
    refuses, the claim waits for, and the set-back heeds where it is a whole one."""
    await conn.execute("SELECT 1 FROM loom.content_shards WHERE shard = $1 FOR UPDATE", shard_id)


async def lock_entry(conn: Any, org: str, namespace: str) -> Entry | None:
    """`namespace`'s row, read under its lock until the transaction of `conn` ends, None
    when it is gone: a move's claim of its source copy's drop reads the row under it, and a
    restore's set-back of the namespace reads the move under it (`lock_namespace`), so one
    of them owns the source copy (`content_moves.claim_drop`)."""
    row = await _locked_row(conn, org, namespace)
    return None if row is None else await _entry_of(conn, org, row)


async def lock_namespace(conn: Any, org: str, namespace: str) -> None:
    """Lock `namespace`'s row until the transaction of `conn` ends, as `lock_entry` does,
    without reading it."""
    await _locked_row(conn, org, namespace)


async def restore_runs_on(conn: Any, shard_id: int, org: str) -> bool:
    """Whether a restore of shard `shard_id`, whole or of `org`'s namespaces (a whole one
    alone for `org` ''), is unfinished, read under a share lock on the shard's row until the
    transaction of `conn` ends: a restore writes its run's row under that row's lock
    (`lock_shard`), so a run's row commits before this read or after the transaction."""
    await conn.execute("SELECT 1 FROM loom.content_shards WHERE shard = $1 FOR SHARE", shard_id)
    return await _restoring(conn, [shard_id], org)


async def _restoring(conn: Any, shard_ids: list[int], org: str) -> bool:
    found = await conn.fetchval(
        "SELECT count(*) > 0 FROM loom.content_restores WHERE shard = ANY($1::bigint[]) "
        "AND org IN ('', $2) AND step <> 'done'",
        shard_ids,
        org,
    )
    return bool(found)


async def _check_move_target(conn: Any, entry: Entry) -> None:
    """ShardRefused when a shard of `entry`'s move target entries, which name a split's
    source and the namespace's other shards too, is not `active` or has an unfinished
    restore, whole or of `entry`'s org. The shards' rows are read under a share lock, which
    a restore's run row is written under (`lock_shard`)."""
    targets = sorted({r.shard for r in entry.target})
    states = await conn.fetch(
        "SELECT state FROM loom.content_shards WHERE shard = ANY($1::bigint[]) FOR SHARE",
        targets,
    )
    if len(states) != len(targets) or any(r["state"] != "active" for r in states):
        raise ShardRefused("a shard the move flips is not active: run the move after its restore")
    if await _restoring(conn, targets, entry.org):
        raise ShardRefused("a restore of a shard the move flips runs: run the move after it")


async def check_set_back(conn: Any, shard_id: int) -> None:
    """ShardRefused when shard `shard_id`, which holds the source copy a restore of a move's
    target sets the namespace back on, is not `active` or has an unfinished whole restore,
    read once the set-back started: a whole restore unfinished before then ends the move
    instead (`content_restore.set_back`), so one found here wrote its run row during the
    set-back. A restore of one org there is no bar: it restores only the namespaces the
    directory places on the shard, and the set-back's namespace is placed on the target
    until the set-back ends. One that takes the namespace once it is placed back, from a
    backup older than that, replays its logs from the flip (`content_moves.set_back_flip`).

    The set-back reads this in the transaction that turns the namespace `restoring` and
    again in the one that places it on the shard, under a share lock on the shard's registry
    row (`restore_runs_on`). A whole restore writes its run row under that row's lock before
    it reads the shard's namespaces, so it finds the namespace placed back, or the set-back
    refuses."""
    if await restore_runs_on(conn, shard_id, ""):
        raise ShardRefused(
            "a whole restore of the move's source shard runs: run this restore again"
        )
    state = await conn.fetchval("SELECT state FROM loom.content_shards WHERE shard = $1", shard_id)
    if state != "active":
        raise ShardRefused(
            "the move's source shard is not active: run this restore again once it is"
        )


async def check_move_target(entry: Entry) -> None:
    """`flip_move`'s check of `entry`'s move target, which a move makes before it stops the
    namespace's writes for the flip, and the flip makes again."""
    async with pg.transaction() as conn:
        await _check_move_target(conn, entry)


async def flip_move(w: Writing, entry: Entry, generation: int) -> Entry:
    """A namespace move's flip: `entry`'s `moving` row `active` on its target entries at
    `generation`, the one the move's `placement` rows hold, its target cleared. ShardRefused
    when the row no longer is `moving` at `entry`'s ids, bucket count, shards, target and
    generation, so a move whose namespace an erasure renumbered, or whose move an erasure
    aborted, never flips; or when a target shard is not `active` or has an unfinished
    restore (`_check_move_target`): a restore that reads the moves flipped onto the shard
    after its run row finds this one, or this one refuses (`lock_shard`). The row as
    written."""
    row = await _row_for_update(w.conn, entry.org, entry.namespace)
    if not (_same_place(row, entry, "moving") and _ranges(row["target"]) == entry.target):
        raise ShardRefused("the namespace's move was aborted or its row changed")
    if generation <= entry.generation:
        raise ShardRefused("a moved namespace serves at a later generation")
    await _check_move_target(w.conn, entry)
    row = await w.conn.fetchrow(
        "UPDATE loom.content_namespaces SET state = 'active', shard = target, target = '[]', "
        "generation = $3, version = version + 1 "
        f"WHERE org = $1 AND namespace = $2 RETURNING {_ENTRY_COLUMNS}",
        entry.org,
        entry.namespace,
        generation,
    )
    await w.bump(entry.org)
    return await _entry_of(w.conn, entry.org, row)


async def abort_move(w: Writing, org: str, namespace: str, ns_id: int) -> Entry | None:
    """End the move of `namespace` while its row is `moving` at `ns_id`: `active` on the
    shards it had, its target cleared. The row as written, or None when it was not moving
    at that id."""
    row = await _locked_row(w.conn, org, namespace)
    if row is None or str(row["state"]) != "moving" or int(row["ns_id"]) != ns_id:
        return None
    return await set_state(w, org, namespace, "active")


async def begin_key_step(w: Writing, entry: Entry) -> Entry:
    """Mark `entry`'s namespace as in a namespace erasure's key step, in the transaction
    that read its holds: from its commit until the key transaction clears it (`renumber`),
    or the erasure fails or a later hold read refuses it (`end_key_step`), a hold placement
    on the namespace answers ERASURE_RUNNING (`pg_legal_holds.in_key_step`), and a move of
    it refuses to start (`start_move`). ShardRefused when the row no longer has the `ns_id`
    and the bucket count `entry` read, whose leases the erasure holds, or is neither
    `active` nor left `dropping` by a held erasure step: a move started since. The row as
    read under its lock, on the shards and at the generation a move that flipped since
    gave it."""
    row = await _row_for_update(w.conn, entry.org, entry.namespace)
    _check_unchanged(row, entry)
    if str(row["state"]) not in ("active", "dropping"):
        raise ShardRefused(f"the namespace turned {row['state']} while its writers were stopped")
    await w.conn.execute(
        "UPDATE loom.content_namespaces SET key_step = true, version = version + 1 "
        "WHERE org = $1 AND namespace = $2",
        entry.org,
        entry.namespace,
    )
    return await _entry_of(w.conn, entry.org, row)


async def end_key_step(w: Writing, entry: Entry) -> None:
    """Clear the key step an erasure marked on `entry`'s namespace, at the `ns_id` it read,
    once the erasure failed after marking it or a hold read refuses it. So a hold can be
    placed while the erasure waits, or after the saga stops retrying."""
    await w.conn.execute(
        "UPDATE loom.content_namespaces SET key_step = false, version = version + 1 "
        "WHERE org = $1 AND namespace = $2 AND ns_id = $3 AND key_step",
        entry.org,
        entry.namespace,
        entry.ns_id,
    )


def _check_unchanged(row: Mapping[str, Any], entry: Entry) -> None:
    if (int(row["ns_id"]), int(row["writer_buckets"])) != (entry.ns_id, entry.writer_buckets):
        raise ShardRefused("the namespace changed while its writers were being stopped")


async def renumber(w: Writing, org: str, namespace: str) -> tuple[Entry, Entry]:
    """A namespace erasure's Postgres step: the namespace takes a fresh `ns_id`, `active`,
    at its first generation, on the shards it had, with its buckets' lease rows released and
    its key step cleared, so it is writable and empty at once. The fresh id is refused where
    a shard's `placement` already holds it, as `place` refuses one. The old row and the new
    one; the old id's lease rows stay until its rows on the shards are gone
    (`forget_leases`)."""
    old = await _entry_of(w.conn, org, await _row_for_update(w.conn, org, namespace))
    [ns_id] = await _draw(w.conn, _NS_IDS, 1)
    for shard_id in old.shard_ids():
        await _refuse_held(w.conn, await _registered_shard(w.conn, shard_id), 0, [ns_id])
    fresh = await w.conn.fetchrow(
        "UPDATE loom.content_namespaces SET ns_id = $3, state = 'active', target = '[]', "
        "generation = 1, key_step = false, version = version + 1 "
        f"WHERE org = $1 AND namespace = $2 RETURNING {_ENTRY_COLUMNS}",
        org,
        namespace,
        ns_id,
    )
    new = await _entry_of(w.conn, org, fresh)
    await leases.insert_released(w.conn, new.lease_names())
    await w.bump(org)
    return old, new


_OPEN_MOVE = (
    "SELECT EXISTS (SELECT 1 FROM loom.content_moves "
    "WHERE org = $1 AND namespace = $2 AND ended_at IS NULL)"
)
# Until a move drops its source copy, it deletes the moved buckets' rows there by the
# document keys the count it started at gives them.
_MOVE_OPEN = "the namespace has an unfinished move: change its buckets after it"


async def bucket_plan(entry: Entry, count: int) -> tuple[ShardRange, ...]:
    """`entry`'s shard entries for `count` writer buckets (`bucket_change`), refused while a
    move of the namespace is unfinished, as `set_writer_buckets` refuses them: read before
    a change of bucket count stops any writer, and by its dry run."""
    if await pg.fetchval(_OPEN_MOVE, entry.org, entry.namespace):
        raise ShardRefused(_MOVE_OPEN)
    return bucket_change(entry, count)


async def set_writer_buckets(w: Writing, entry: Entry, count: int) -> Entry:
    """A change of `entry`'s writer-bucket count to `count`, made while its writers are
    stopped (`content_writer.change_buckets`): the shard entries for the new count
    (`bucket_change`), and a released lease row for each bucket that has none, in the same
    transaction. ShardRefused when the row no longer has the `ns_id` and the count `entry`
    read, or while a move of the namespace is unfinished. The row as written."""
    row = await _row_for_update(w.conn, entry.org, entry.namespace)
    _check_unchanged(row, entry)
    if await w.conn.fetchval(_OPEN_MOVE, entry.org, entry.namespace):
        raise ShardRefused(_MOVE_OPEN)
    now = await _entry_of(w.conn, entry.org, row)
    ranges = bucket_change(now, count)
    row = await w.conn.fetchrow(
        "UPDATE loom.content_namespaces SET writer_buckets = $3, shard = $4, "
        f"version = version + 1 WHERE org = $1 AND namespace = $2 RETURNING {_ENTRY_COLUMNS}",
        entry.org,
        entry.namespace,
        count,
        _ranges_json(ranges),
    )
    new = await _entry_of(w.conn, entry.org, row)
    await leases.insert_released(w.conn, new.lease_names())
    await w.bump(entry.org)
    return new


async def namespaces_on(conn: Any, shard_id: int) -> list[Entry]:
    """The directory rows of every namespace whose writer buckets shard `shard_id` holds, of
    every org, in (org, namespace) order: a restore's read of what it restores."""
    rows = await conn.fetch(
        f"SELECT n.org, o.org_id, {', '.join(f'n.{c}' for c in _ENTRY_COLUMNS.split(', '))} "
        "FROM loom.content_namespaces n JOIN loom.content_orgs o ON o.org = n.org "
        "WHERE n.shard @> jsonb_build_array(jsonb_build_object('shard', $1::bigint)) "
        "ORDER BY n.org, n.namespace",
        shard_id,
    )
    return [_entry(str(r["org"]), int(r["org_id"]), r) for r in rows]


async def named_ns_ids(conn: Any, ns_ids: Collection[int]) -> set[int]:
    """Of `ns_ids`, those a directory row of this cell names, wherever it places them."""
    rows = await conn.fetch(
        "SELECT ns_id FROM loom.content_namespaces WHERE ns_id = ANY($1::bigint[])",
        sorted(ns_ids),
    )
    return {int(r["ns_id"]) for r in rows}


async def start_restore(w: Writing, entry: Entry) -> Entry | None:
    """A namespace a restore takes out of reads and writes: `restoring`, from `active` or
    from the `restoring` an earlier attempt left, its state read under the row's lock.
    ShardRefused when it is in another state (a move or a drop runs on it) or no longer at
    `entry`'s ids and generation. The row as written, or None when the row is gone (its
    org was deleted since the restore read it): the restore leaves it out."""
    row = await _locked_row(w.conn, entry.org, entry.namespace)
    if row is None:
        return None
    state = str(row["state"])
    if state not in ("active", "restoring"):
        raise ShardRefused(f"namespace {entry.quoted()} is {state}: retry after it")
    if (int(row["ns_id"]), int(row["generation"])) != (entry.ns_id, entry.generation):
        raise ShardRefused("the namespace changed while the restore read it")
    if state == "active":
        row = await w.conn.fetchrow(
            "UPDATE loom.content_namespaces SET state = 'restoring', version = version + 1 "
            f"WHERE org = $1 AND namespace = $2 RETURNING {_ENTRY_COLUMNS}",
            entry.org,
            entry.namespace,
        )
        await w.bump(entry.org)
    return await _entry_of(w.conn, entry.org, row)


async def end_restore(
    w: Writing, entry: Entry, generation: int, *, lost: int = 0, into: int = 0
) -> Entry:
    """A restored namespace serves again: `active` at `generation`, the one its shards'
    `placement` rows now hold, and after a whole shard's restore its writer buckets on the
    `lost` shard held by shard `into`, the one the restore registered. ShardRefused when
    the row is gone or no longer `restoring` at `entry`'s ids and generation."""
    row = await _locked_row(w.conn, entry.org, entry.namespace)
    if row is None:
        raise ShardRefused(
            f"namespace {entry.quoted()} was deleted while it was restored: run the restore again"
        )
    if (str(row["state"]), int(row["ns_id"]), int(row["generation"])) != (
        "restoring",
        entry.ns_id,
        entry.generation,
    ):
        raise ShardRefused("the namespace changed while it was being restored")
    if generation <= entry.generation:
        raise ShardRefused("a restored namespace serves at a later generation")
    ranges = merged(
        ShardRange(r.first, r.last, into if into and r.shard == lost else r.shard)
        for r in _ranges(row["shard"])
    )
    row = await w.conn.fetchrow(
        "UPDATE loom.content_namespaces SET state = 'active', shard = $3, "
        "generation = $4, version = version + 1 "
        f"WHERE org = $1 AND namespace = $2 RETURNING {_ENTRY_COLUMNS}",
        entry.org,
        entry.namespace,
        _ranges_json(ranges),
        generation,
    )
    await w.bump(entry.org)
    return await _entry_of(w.conn, entry.org, row)


async def set_shard_state(w: Writing, shard_id: int, state: str) -> None:
    """Set shard `shard_id` `closed`, so it takes no new namespace (a shard a restore
    restores, or registered and has not finished), `active` again, or `replaced` once a
    restore moved its namespaces to the shard it registered (`REPLACED`)."""
    await w.conn.execute(
        "UPDATE loom.content_shards SET state = $2 WHERE shard = $1", shard_id, state
    )
    await w.bump("", REGISTRY_KIND)


async def forget_leases(w: Writing, org_id: int, ns_id: int) -> None:
    """Delete every writer lease row of an `ns_id` whose rows on the shards are gone."""
    await leases.delete_rows(w.conn, f"{WRITER_LEASE}:{org_id}:{ns_id}:")


async def forget_org(org: str, org_id: int, warehouses: Collection[str], limit: int) -> None:
    """An org deletion's directory rows, once no shard holds a row of the org
    (docs/architecture/content-shards.md#deleting-an-org): its writer lease rows, its
    namespaces' moves, then their rows, at most `limit` a transaction each, its dedicated
    shards' rows, the warehouses of `warehouses` no shard row names any more, then its
    `content_orgs` row, last, so a step cut short finds the org's id again."""
    async with writing() as w:
        await leases.delete_rows(w.conn, f"{WRITER_LEASE}:{org_id}:")
    while True:
        async with pg.transaction() as conn:
            n = await conn.fetchval(
                "WITH gone AS (DELETE FROM loom.content_moves WHERE org = $1 "
                "AND move_id IN (SELECT move_id FROM loom.content_moves WHERE org = $1 "
                "ORDER BY move_id LIMIT $2) RETURNING 1) SELECT count(*) FROM gone",
                org,
                limit,
            )
        if n < limit:
            break
    while True:
        async with writing() as w:
            n = await w.conn.fetchval(
                "WITH gone AS (DELETE FROM loom.content_namespaces WHERE org = $1 "
                "AND namespace IN (SELECT namespace FROM loom.content_namespaces WHERE org = $1 "
                "ORDER BY namespace LIMIT $2) RETURNING 1) SELECT count(*) FROM gone",
                org,
                limit,
            )
            await w.bump(org)
        if n < limit:
            break
    async with writing() as w:
        await w.conn.execute(
            "DELETE FROM loom.content_shards WHERE org = $1 AND kind = 'dedicated'", org
        )
        await w.conn.execute(
            "DELETE FROM loom.content_warehouses AS h WHERE warehouse = ANY($1::text[]) "
            "AND NOT EXISTS (SELECT 1 FROM loom.content_shards AS s "
            "WHERE s.warehouse = h.warehouse)",
            sorted(warehouses),
        )
        await w.bump("", REGISTRY_KIND)
    async with writing() as w:
        await w.conn.execute("DELETE FROM loom.content_orgs WHERE org = $1", org)
        await w.bump(org)


# -- an org's move between cells (docs/architecture/cells.md#content-shards) ---------------


async def org_rows(conn: Any, org: str) -> list[Entry]:
    """Every directory row of `org` on `conn`, in namespace order: a read of a cell whose
    directory this process does not cache."""
    org_id = await conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org)
    if org_id is None:
        return []
    rows = await conn.fetch(
        f"SELECT {_ENTRY_COLUMNS} FROM loom.content_namespaces WHERE org = $1 ORDER BY namespace",
        org,
    )
    return [_entry(org, int(org_id), r) for r in rows]


async def shards_on(conn: Any) -> dict[int, Shard]:
    """Every shard row on `conn`, by id."""
    rows = await conn.fetch(f"SELECT {_SHARD_COLUMNS} FROM loom.content_shards")
    return {s.shard: s for s in map(_shard, rows)}


async def warehouses_on(conn: Any) -> dict[str, Warehouse]:
    """Every warehouse row on `conn`, by name."""
    rows = await conn.fetch(f"SELECT {_WAREHOUSE_COLUMNS} FROM loom.content_warehouses")
    return {w.name: w for w in map(_warehouse, rows)}


async def next_generation(w: Writing, org: str) -> None:
    """At the switch of `org`'s move to this cell: every namespace of `org` one generation
    on, so a writer of the cell it left, still at the old one, fails the head-insert guard
    once `placement` names this cell at the new one, and a released lease row for each of
    its writer buckets, which the move found released or expired at the cell it left."""
    rows = await w.conn.fetch(
        "UPDATE loom.content_namespaces SET generation = generation + 1, version = version + 1 "
        "WHERE org = $1 RETURNING ns_id, writer_buckets",
        org,
    )
    if not rows:
        return
    org_id = int(await w.conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org))
    names = [
        name
        for r in rows
        for name in writer_leases(org_id, int(r["ns_id"]), int(r["writer_buckets"]))
    ]
    await leases.insert_released(w.conn, names)
    await w.bump(org)


async def detach(w: Writing, org: str) -> list[int]:
    """At removal of `org` from the cell it left: its dedicated shards' rows, and the rows
    of their warehouses no other shard names. The shards detached."""
    rows = await w.conn.fetch(
        "DELETE FROM loom.content_shards WHERE org = $1 RETURNING shard, warehouse", org
    )
    if not rows:
        return []
    await w.conn.execute(
        "DELETE FROM loom.content_warehouses AS w WHERE warehouse = ANY($1::text[]) "
        "AND NOT EXISTS (SELECT 1 FROM loom.content_shards s WHERE s.warehouse = w.warehouse)",
        sorted({str(r["warehouse"]) for r in rows}),
    )
    await w.bump("", REGISTRY_KIND)
    return sorted(int(r["shard"]) for r in rows)


# A change of model's directory writes serialise on this lock, so two processes starting
# switches at once do not both see room for one more, and a boot's choice of the rows'
# models does not interleave with a step's write.
_SWITCH_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('loom.content_model_switch', 0))"


async def set_models(
    w: Writing, entry: Entry, models: Sequence[str], retired: Sequence[str]
) -> Entry | None:
    """Name `models` and `retired` on `entry`'s row while the row still has the `ns_id`,
    the models and the retired models `entry` read: the row as written, or None when it
    moved on meanwhile."""
    await w.conn.execute(_SWITCH_LOCK)
    row = await w.conn.fetchrow(
        "UPDATE loom.content_namespaces SET models = $6, retired = $7, version = version + 1 "
        "WHERE org = $1 AND namespace = $2 AND ns_id = $3 AND models = $4 AND retired = $5 "
        f"RETURNING {_ENTRY_COLUMNS}",
        entry.org,
        entry.namespace,
        entry.ns_id,
        list(entry.models),
        list(entry.retired),
        list(models),
        list(retired),
    )
    if row is None:
        return None
    await w.bump(entry.org)
    return await _entry_of(w.conn, entry.org, row)


async def unchanged(entry: Entry) -> bool:
    """Whether `entry`'s row still has the `ns_id`, the models and the retired models
    `entry` read."""
    return bool(
        await pg.fetchval(
            "SELECT EXISTS (SELECT 1 FROM loom.content_namespaces WHERE org = $1 "
            "AND namespace = $2 AND ns_id = $3 AND models = $4 AND retired = $5)",
            entry.org,
            entry.namespace,
            entry.ns_id,
            list(entry.models),
            list(entry.retired),
        )
    )


_SWITCHING = "cardinality(models) = 2 OR cardinality(retired) > 0"
_RETURNING = "RETURNING n.org, " + ", ".join(f"n.{c}" for c in _ENTRY_COLUMNS.split(", "))
# Each switching row whose last model (the one it switches to, or else the one it serves)
# is not `$1`: the model it switched to is retired, unless it is already, and the row
# switches to `$1`, or serves it alone when it serves `$1` already. A model a row both
# switches to and retires is built once its old space is deleted.
_REDIRECT = (
    "UPDATE loom.content_namespaces AS n SET "
    "retired = CASE WHEN cardinality(n.models) = 2 AND NOT n.models[2] = ANY(n.retired) "
    "THEN array_append(n.retired, n.models[2]) ELSE n.retired END, "
    "models = CASE WHEN n.models[1] = $1 THEN ARRAY[n.models[1]] "
    "ELSE ARRAY[n.models[1], $1] END, version = n.version + 1 "
    f"WHERE ({_SWITCHING}) AND n.models[cardinality(n.models)] <> $1 {_RETURNING}"
)
# The active rows that are not switching and serve another model than `$1`, in name order,
# up to the room `$2` leaves beside the rows switching: each starts switching to `$1`.
_START = (
    "WITH picked AS (SELECT org, namespace FROM loom.content_namespaces "
    "WHERE state = 'active' AND cardinality(models) = 1 AND cardinality(retired) = 0 "
    "AND models[1] <> $1 ORDER BY org, namespace LIMIT greatest($2 - "
    f"(SELECT count(*) FROM loom.content_namespaces WHERE {_SWITCHING}), 0)) "
    "UPDATE loom.content_namespaces AS n SET models = ARRAY[n.models[1], $1], "
    "version = n.version + 1 FROM picked AS p WHERE n.org = p.org AND n.namespace = p.namespace "
    f"{_RETURNING}"
)


async def redirect_switches(w: Writing, model: str) -> list[Entry]:
    """Point every switching row, one naming two models or retiring one, at `model`: a
    boot's choice. The rows written."""
    await w.conn.execute(_SWITCH_LOCK)
    return await _written(w, await w.conn.fetch(_REDIRECT, model))


async def start_switches(w: Writing, model: str, limit: int) -> list[Entry]:
    """Start switching to `model` the active rows that serve another model and are not
    switching, while at most `limit` rows switch. The rows written."""
    await w.conn.execute(_SWITCH_LOCK)
    return await _written(w, await w.conn.fetch(_START, model, limit))


async def _written(w: Writing, rows: Sequence[Mapping[str, Any]]) -> list[Entry]:
    written = [await _entry_of(w.conn, str(row["org"]), row) for row in rows]
    for org in dict.fromkeys(e.org for e in written):
        await w.bump(org)
    return written


# Every active namespace of the cell that switches models or retires one, with its org's id.
_SWITCHING_ROWS = (
    "SELECT n.org, o.org_id, "
    + ", ".join(f"n.{c}" for c in _ENTRY_COLUMNS.split(", "))
    + " FROM loom.content_namespaces AS n JOIN loom.content_orgs AS o ON o.org = n.org "
    f"WHERE n.state = 'active' AND ({_SWITCHING}) ORDER BY n.org, n.namespace"
)


async def switching() -> list[Entry]:
    """The cell's active namespaces that switch models or retire one, read from Postgres."""
    rows = await pg.fetch(_SWITCHING_ROWS)
    return [_entry(str(r["org"]), int(r["org_id"]), r) for r in rows]


# The org's id, and each shard its namespaces' rows name, a move's target shards included,
# with the namespace ids it holds.
_ORG_PLACES = (
    "SELECT (SELECT org_id FROM loom.content_orgs WHERE org = $1) AS org_id, "
    "ARRAY(SELECT DISTINCT ARRAY[(e->>'shard')::bigint, n.ns_id] "
    "FROM loom.content_namespaces AS n, jsonb_array_elements(n.shard || n.target) AS e "
    "WHERE n.org = $1) AS places"
)


async def org_places(org: str) -> tuple[int | None, dict[int, list[int]]]:
    """`org`'s id, None when it has no content namespace, and each shard that holds its
    namespaces with their ids, read from Postgres."""
    row = await pg.fetchrow(_ORG_PLACES, org)
    org_id = row["org_id"]
    places: dict[int, list[int]] = {}
    for shard, ns_id in sorted(row["places"] or []):
        places.setdefault(int(shard), []).append(int(ns_id))
    return (None if org_id is None else int(org_id)), places


# A content namespace's id, its models (the serving one first) and the models it retires.
NamespaceModels = tuple[int, tuple[str, ...], tuple[str, ...]]

# Each shard of the org's namespaces that name a model, as `_ORG_PLACES` finds them, with
# the namespace's id, its models and the models it retires.
_ORG_MODELS = (
    "SELECT DISTINCT o.org_id, (e->>'shard')::bigint AS shard, n.ns_id, n.models, n.retired "
    "FROM loom.content_orgs AS o JOIN loom.content_namespaces AS n ON n.org = o.org "
    "CROSS JOIN LATERAL jsonb_array_elements(n.shard || n.target) AS e "
    "WHERE o.org = $1 AND cardinality(n.models) > 0"
)


async def org_models(org: str) -> tuple[int | None, dict[int, list[NamespaceModels]]]:
    """`org`'s id, None when none of its content namespaces names a model, and each shard
    that holds those namespaces with each one's id, models and retired models, read from
    Postgres."""
    rows = await pg.fetch(_ORG_MODELS, org)
    places: dict[int, list[NamespaceModels]] = {}
    for r in sorted(rows, key=lambda r: (r["shard"], r["ns_id"])):
        found = (int(r["ns_id"]), tuple(r["models"]), tuple(r["retired"]))
        places.setdefault(int(r["shard"]), []).append(found)
    return (int(rows[0]["org_id"]) if rows else None), places


async def placed(pairs: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
    """Which of the (org, namespace) `pairs` are content namespaces, read from Postgres in
    one statement; none, with no statement, outside the Postgres authority."""
    wanted = sorted(set(pairs))
    if not wanted or not pg.enabled():
        return set()
    rows = await pg.fetch(
        "SELECT n.org, n.namespace FROM unnest($1::text[], $2::text[]) AS w(org, namespace) "
        "JOIN loom.content_namespaces AS n ON n.org = w.org AND n.namespace = w.namespace",
        [org for org, _ in wanted],
        [namespace for _, namespace in wanted],
    )
    return {(str(r["org"]), str(r["namespace"])) for r in rows}


async def serving_models() -> list[str]:
    """The models the cell's content namespaces serve."""
    rows = await pg.fetch(
        "SELECT DISTINCT models[1] AS model FROM loom.content_namespaces "
        "WHERE cardinality(models) > 0"
    )
    return [str(r["model"]) for r in rows]


# -- reads --------------------------------------------------------------------------------

# One snapshot: the org's cache generation and id beside each name of `$2`, with its row
# when it has one and, when it has none, whether it was created (a registry or mirror row).
# `loom.knowledge_mirrors` has no index by mirror name, so only a name of a mirror's form
# (`$4`) looks one up: every mirror is named so (`naming.new_mirror_name`).
_READ_ORG = (
    "SELECT (SELECT generation FROM loom.cache_generations WHERE org = $1 AND kind = $3) AS g, "
    "(SELECT org_id FROM loom.content_orgs WHERE org = $1) AS org_id, "
    "w.name AS namespace, n.ns_id, n.shard, n.target, n.state, n.generation, "
    "n.writer_buckets, n.models, n.retired, CASE WHEN n.ns_id IS NULL THEN "
    "EXISTS (SELECT 1 FROM loom.namespaces WHERE org = $1 AND namespace = w.name) "
    "OR EXISTS (SELECT 1 FROM loom.knowledge_mirrors "
    "WHERE org = $1 AND mirror = w.name AND w.name = ANY($4::text[])) "
    "END AS created "
    "FROM unnest($2::text[]) AS w(name) "
    "LEFT JOIN loom.content_namespaces AS n ON n.org = $1 AND n.namespace = w.name"
)


def _entry(org: str, org_id: int, row: Mapping[str, Any]) -> Entry:
    return Entry(
        org,
        str(row["namespace"]),
        org_id,
        int(row["ns_id"]),
        _ranges(row["shard"]),
        str(row["state"]),
        int(row["generation"]),
        int(row["writer_buckets"]),
        _ranges(row["target"]),
        tuple(row["models"]),
        tuple(row["retired"]),
    )


async def _entry_of(conn: Any, org: str, row: Mapping[str, Any]) -> Entry:
    org_id = await conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org)
    return _entry(org, int(org_id), row)


@dataclass
class _Org:
    """What this process found of an org: the cache generation the read began at, when that
    generation was last found current, and the rows it found."""

    generation: int
    checked_at: float
    org_id: int | None
    rows: dict[str, Entry]


# An org's entry holds only the namespaces found, so its size follows use. The rows hold no
# content: names and ids. A change is a generation's move, which `current` checks at least
# every `acl_watermark_max_stale_seconds`, so nothing expires.
_orgs: TtlCache[str, _Org] = TtlCache(math.inf, name="content.directory", maxsize=4096)


async def _read_org(org: str, names: Sequence[str]) -> tuple[_Org, list[str]]:
    """The rows `names` of `org` have, at the org's cache generation, and the names that
    were created yet have no row (only a bug leaves one)."""
    mirrors = [n for n in names if naming.is_mirror_name(n)]
    rows = await pg.fetch(_READ_ORG, org, list(names), KIND, mirrors)
    first = rows[0]
    org_id = None if first["org_id"] is None else int(first["org_id"])
    entries: dict[str, Entry] = {}
    unplaced: list[str] = []
    for r in rows:
        if r["ns_id"] is not None and org_id is not None:
            entries[str(r["namespace"])] = _entry(org, org_id, r)
        elif r["created"]:
            unplaced.append(str(r["namespace"]))
    return _Org(int(first["g"] or 0), time.monotonic(), org_id, entries), unplaced


async def current(org: str, kind: str, generation: int, checked_at: float) -> float | None:
    """Whether what was read of (`org`, `kind`) at `generation`, last found current at
    `checked_at`, may still be served: the time it was last found current, or None.

    A process whose listener was heard within the stale bound drops it on a notice of a
    newer generation, and reads the generation itself once `acl_watermark_max_stale_seconds`
    passed, since a notice can be lost (it is sent best effort, and never by a process that
    dies at its commit). Any other process reads it once `acl_watermark_poll_seconds`
    passed. Nothing is served past the stale bound without a good read."""
    now = time.monotonic()
    listening = grant_cache.fresh()
    if listening and grant_cache.seen_generation(org, kind) > generation:
        return None
    stale_after = settings.acl_watermark_max_stale_seconds
    if now - checked_at < (stale_after if listening else settings.acl_watermark_poll_seconds):
        return checked_at
    try:
        found = await pg_generations.current(kind, org)
    except Exception as e:  # noqa: BLE001 — a failed read keeps the entry until the stale bound
        log.warning("content directory: cannot read a cache generation: %s", log_value(e))
        return checked_at if now - checked_at < stale_after else None
    return now if found == generation else None


async def _entries(org: str, names: Sequence[str]) -> tuple[_Org, list[str]]:
    """The org's entry holding a row for each of `names` that has one, and the names that
    were created yet have no row."""
    cached = _orgs.get(org)
    if cached is not None:
        checked = await current(org, KIND, cached.generation, cached.checked_at)
        if checked is None:
            cached = None
        else:
            cached.checked_at = checked
    if cached is not None and all(n in cached.rows for n in names):
        return cached, []
    started = _orgs.generation
    # Every name, not only the missing ones: when the org's generation moved since the
    # cached read, this read replaces those rows too.
    read, unplaced = await _read_org(org, names)
    if cached is not None and read.generation == cached.generation:
        read.rows = {**cached.rows, **read.rows}
    _orgs.put(org, read, generation=started)
    return read, unplaced


def forget(org: str) -> None:
    """Drop what this process read of `org` (a `moved` answer)."""
    _orgs.pop(org)


def clear() -> None:
    _orgs.clear()
    _registry.clear()


async def resolve(org: str, namespaces: Sequence[str]) -> Resolution:
    """The directory rows of `namespaces` of `org`, the token's org, each a namespace the
    caller reads. A `restoring` or `dropping` namespace is left out and named; a name never
    created has no row and is left out unnamed, as an empty namespace answers. A created
    namespace with no row raises NamespaceNotPlaced. A name with no row is read from
    Postgres each time, so a creation needs no notice."""
    names = sorted(set(namespaces))
    if not names:
        return Resolution({})
    entry, unplaced = await _entries(org, names)
    if unplaced:
        raise NamespaceNotPlaced("a content namespace has no directory row")
    placed: dict[str, Entry] = {}
    left_out: list[str] = []
    for name in names:
        row = entry.rows.get(name)
        if row is None:
            continue
        if row.state in LEFT_OUT_STATES:
            left_out.append(name)
        else:
            placed[name] = row
    dropping = tuple(n for n in left_out if entry.rows[n].state == "dropping")
    return Resolution(placed, tuple(left_out), dropping)


async def org_entries(org: str, namespaces: Sequence[str] | None = None) -> list[Entry]:
    """The directory rows of `org`, of `namespaces` alone when given, read from Postgres and
    not the cache, in name order: an erasure step's read."""
    names = None if namespaces is None else sorted(set(namespaces))
    rows = await pg.fetch(
        f"SELECT o.org_id, {', '.join(f'n.{c}' for c in _ENTRY_COLUMNS.split(', '))} "
        "FROM loom.content_namespaces n JOIN loom.content_orgs o ON o.org = n.org "
        "WHERE n.org = $1 AND ($2::text[] IS NULL OR n.namespace = ANY($2::text[])) "
        "ORDER BY n.namespace",
        org,
        names,
    )
    return [_entry(org, int(r["org_id"]), r) for r in rows]


async def names_after(after: tuple[str, str] | None, limit: int) -> list[tuple[str, str]]:
    """Up to `limit` (org, namespace) pairs of the directory past `after`, in that order,
    read from Postgres and not the cache: a page of every org's content namespaces."""
    org, namespace = after or ("", "")
    rows = await pg.fetch(
        "SELECT org, namespace FROM loom.content_namespaces WHERE (org, namespace) > ($1, $2) "
        "ORDER BY org, namespace LIMIT $3",
        org,
        namespace,
        limit,
    )
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


async def placed_orgs(orgs: Collection[str]) -> set[str]:
    """Those of `orgs` with a content namespace."""
    rows = await pg.fetch(
        "SELECT DISTINCT org FROM loom.content_namespaces WHERE org = ANY($1::text[])",
        sorted(orgs),
    )
    return {str(r["org"]) for r in rows}


async def any_placed() -> bool:
    """Whether the cell has any content namespace."""
    return bool(await pg.fetchval("SELECT EXISTS (SELECT 1 FROM loom.content_namespaces)"))


async def read_for_write(org: str, namespace: str) -> Entry:
    """A writer's read of its namespace's row, from Postgres and not the cache, at a lease
    take and at a `moved` answer: a `dropping` namespace refuses with ERASURE_RUNNING (409)
    until its erasure is acknowledged, a `restoring` one with 503 until its restore ends."""
    read, _ = await _read_org(org, [namespace])
    row = read.rows.get(namespace)
    if row is None:
        raise NamespaceNotPlaced("a content namespace has no directory row")
    if row.state == "dropping":
        raise ErasureRunningError(
            "an erasure of this namespace is running: retry once it finishes (erasure.status)"
        )
    if row.state == "restoring":
        raise NamespaceRestoring()
    return row


# -- the shard registry, cached whole -----------------------------------------------------


@dataclass
class _Registry:
    generation: int
    checked_at: float
    shards: dict[int, Shard]
    warehouses: dict[str, Warehouse]


_registry: TtlCache[str, _Registry] = TtlCache(math.inf, name="content.registry", maxsize=1)

_READ_REGISTRY = (
    "SELECT (SELECT generation FROM loom.cache_generations WHERE org = '' AND kind = $1) AS g, "
    "(SELECT coalesce(json_agg(s), '[]') FROM "
    f"(SELECT {_SHARD_COLUMNS} FROM loom.content_shards) AS s) AS shards, "
    "(SELECT coalesce(json_agg(w), '[]') FROM "
    f"(SELECT {_WAREHOUSE_COLUMNS} FROM loom.content_warehouses) AS w) AS warehouses"
)


def _warehouse(row: Mapping[str, Any]) -> Warehouse:
    # `services` is the writer's endpoint, then the search service's; a row of another
    # length raises, as only `register_warehouse` writes one.
    writer, search = row["services"]
    replicas = (int(row["search_replicas_min"]), int(row["search_replicas_max"]))
    return Warehouse(
        str(row["warehouse"]),
        str(writer),
        str(search),
        replicas,
        str(row["cloud_service"]),
        int(row["writer_replicas"]),
    )


async def registry() -> _Registry:
    """Every shard and warehouse row, as this process last read them while still current.
    The deployment's rows and generation are every caller's, so their reads are the
    request's private work (`ch.uncounted_in_request`)."""
    cached = _registry.get("")
    if cached is not None:
        with ch.uncounted_in_request():
            checked = await current("", REGISTRY_KIND, cached.generation, cached.checked_at)
        if checked is not None:
            cached.checked_at = checked
            return cached
    started = _registry.generation
    with ch.uncounted_in_request():
        row = await pg.fetchrow(_READ_REGISTRY, REGISTRY_KIND)
    read = _Registry(
        int(row["g"] or 0),
        time.monotonic(),
        {s.shard: s for s in map(_shard, row["shards"])},
        {w.name: w for w in map(_warehouse, row["warehouses"])},
    )
    _registry.put("", read, generation=started)
    return read


async def serving_shards() -> list[int]:
    """Every registered shard a pass walks, in order: all but those a whole shard's restore
    replaced, whose rows nothing reads again."""
    return sorted(s.shard for s in (await registry()).shards.values() if s.state != REPLACED)


async def _registered[T](find: Callable[[_Registry], T | None], missing: str) -> T:
    """What `find` finds in the registry; a miss reads it again once, since a row
    registered since this process's read may not have been heard of yet."""
    found = find(await registry())
    if found is None:
        _registry.clear()
        found = find(await registry())
    if found is None:
        raise NamespaceNotPlaced(missing)
    return found


async def get_shard(shard_id: int) -> Shard:
    return await _registered(
        lambda r: r.shards.get(shard_id), "a directory row names a content shard not registered"
    )


async def get_warehouse(name: str) -> Warehouse:
    return await _registered(
        lambda r: r.warehouses.get(name), "a content shard names a warehouse not registered"
    )
