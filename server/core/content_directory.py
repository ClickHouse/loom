"""The content directory under the Postgres authority (docs/architecture/content-directory.md).

With the creation hook registered (`place_on_creation`, server/core/namespace_creation.py),
every content namespace, mirrors included, has one row in `loom.content_namespaces`, made in
the transaction that creates it (`place`): its numeric `ns_id`, the content shards that hold
its writer buckets, its state and its generation. Its org has one row in
`loom.content_orgs`, made with its first namespace, holding the numeric `org_id` every shard
key leads with. The shard registry names each content shard's kind, warehouse and database
(`register_shard`) and each warehouse's members (`register_warehouse`). This module is the
only writer of those tables (tests/unit/test_content_directory.py checks it).

Ids are unique in the fleet: the cell's number (`LOOM_CELL_NUMBER`) in the high bits and the
cell's sequence in the low 48, never reused. A row changes only with its namespace's
placement: creation, a move, a split, a change of writer buckets, a drop or a restore; never
with a write. Each change bumps the org's `content_directory` cache generation in its own
transaction (`Writing`), announced once it commits; a registry change bumps the
`content_registry` generation of org ''.

Each process caches what it read, per org, and the registry whole, kept as the grant cache
keeps its rows: a web process hears a generation's change on its listen session, or reads it
by the listener's poll; a process that runs neither, the workers child or the CLI, reads the
org's generation itself at most every `acl_watermark_poll_seconds`. With neither within
`acl_watermark_max_stale_seconds`, nothing cached is served and each call reads Postgres. A
failed read refuses the call (503 POSTGRES_UNAVAILABLE).

ClickHouse-only and Loom Lite never call this module: the server registers no creation hook,
so no namespace gets a row until a deployment's switch to content shards registers
`place_on_creation`, and every other caller branches on `pg.enabled()`.
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from server.core import grant_cache, leases, pg, pg_generations
from server.core.errors import BackendUnavailableError, ErasureRunningError
from server.core.logging_config import log_value
from server.core.read_envelope import LegCoverage
from server.core.ttl_cache import TtlCache
from server.settings import settings

log = logging.getLogger(__name__)

# The cache generations: an org's directory rows, and the registry (on org '').
KIND = "content_directory"
REGISTRY_KIND = "content_registry"

STATES = ("active", "moving", "restoring", "dropping")
# Read from their shards; a `moving` namespace is read from its source until the flip.
READABLE = frozenset({"active", "moving"})
# Left out of every read and named in `coverage`: rows on the shard may be masked or partly
# copied back.
LEFT_OUT = frozenset({"restoring", "dropping"})
SHARD_KINDS = ("pooled", "dedicated")

# The low bits of an id hold the cell's sequence; the cell's number sits above them.
ID_BITS = 48
# Writer buckets: at most 16 on one shard, at most 64 for a namespace spread over shards.
ONE_SHARD_BUCKETS = 16
SPREAD_BUCKETS = 64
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

    def shard_of_bucket(self, bucket: int) -> int:
        for r in self.shards:
            if r.first <= bucket <= r.last:
                return r.shard
        raise NamespaceNotPlaced("a writer bucket is in no shard entry of its namespace")

    def shard_of(self, doc_key: int) -> int:
        """The shard that holds document key `doc_key` (64 bits)."""
        return self.shard_of_bucket(bucket_of(doc_key, self.writer_buckets))

    def shard_ids(self) -> tuple[int, ...]:
        return tuple(dict.fromkeys(r.shard for r in self.shards))

    def lease_names(self) -> list[str]:
        return writer_leases(self.org_id, self.ns_id, self.writer_buckets)


@dataclass(frozen=True)
class Member:
    """A warehouse's member: its endpoint (`host:port`), whether it takes the inserts,
    whether it is the spare, and the start time (epoch seconds) at which it was last found
    warm, None for none."""

    name: str
    inserts: bool
    spare: bool = False
    started_at: float | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "inserts": self.inserts,
            "spare": self.spare,
            "started_at": self.started_at,
        }


@dataclass(frozen=True)
class Warehouse:
    name: str
    members: tuple[Member, ...]

    def inserting(self) -> Member:
        """The member that takes every insert, merge and statement of its shards."""
        for member in self.members:
            if member.inserts:
                return member
        raise BackendUnavailableError("a content warehouse has no inserting member; retry")


@dataclass(frozen=True)
class Shard:
    shard: int
    kind: str
    org: str  # '' for a pooled shard
    warehouse: str
    database: str
    state: str
    target_bytes: int


@dataclass(frozen=True)
class Resolution:
    """What `resolve` found: the readable namespaces' rows by name, and the namespaces left
    out of the read, by name."""

    placed: Mapping[str, Entry]
    left_out: tuple[str, ...] = ()

    def coverage(self, leg: str = "knowledge") -> LegCoverage | None:
        """The read's coverage entry for the namespaces left out, or None for none. Their
        names only: the caller reads each of them (`resolve`)."""
        if not self.left_out:
            return None
        return LegCoverage(
            leg=leg,
            state="partial",
            reason="namespace_unavailable",
            namespaces=list(self.left_out),
        )


def fleet_id(cell: int, low: int) -> int:
    return cell << ID_BITS | low


def cell_of(fleet: int) -> int:
    return fleet >> ID_BITS


def bucket_of(doc_key: int, writer_buckets: int) -> int:
    """The writer bucket of a 64-bit document key: buckets are equal ranges of the key, so
    doubling the count splits each range in two."""
    return (doc_key % (1 << 64)) * writer_buckets >> 64


def writer_leases(org_id: int, ns_id: int, writer_buckets: int) -> list[str]:
    return [f"{WRITER_LEASE}:{org_id}:{ns_id}:{b}" for b in range(writer_buckets)]


def one_entry(shard: int, writer_buckets: int) -> tuple[ShardRange, ...]:
    return (ShardRange(0, writer_buckets - 1, shard),)


def check_ranges(ranges: Sequence[ShardRange], writer_buckets: int) -> None:
    """Refuse a shard list that does not cover buckets 0 to `writer_buckets - 1` once, in
    order, or a bucket count past its bound (16 on one shard, 64 spread)."""
    bound = ONE_SHARD_BUCKETS if len(ranges) == 1 else SPREAD_BUCKETS
    if not 1 <= writer_buckets <= bound:
        raise ShardRefused(f"a namespace on {len(ranges)} shard(s) takes 1 to {bound} buckets")
    following = 0
    for r in ranges:
        if r.first != following or r.last < r.first:
            raise ShardRefused("the shard entries must cover the writer buckets once, in order")
        following = r.last + 1
    if following != writer_buckets:
        raise ShardRefused("the shard entries must cover every writer bucket")


def _ranges_json(ranges: Iterable[ShardRange]) -> list[dict[str, int]]:
    return [{"first": r.first, "last": r.last, "shard": r.shard} for r in ranges]


def _ranges(value: Any) -> tuple[ShardRange, ...]:
    return tuple(ShardRange(int(r["first"]), int(r["last"]), int(r["shard"])) for r in value)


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


async def register_warehouse(w: Writing, warehouse: str, member: str) -> Warehouse:
    """Register a warehouse with its one member, `member` (its endpoint, `host:port`), which
    takes the inserts."""
    if not warehouse or not _endpoint(member):
        raise ShardRefused("a warehouse needs a name and a member endpoint host:port")
    row = Warehouse(warehouse, (Member(member, inserts=True),))
    await w.conn.execute(
        "INSERT INTO loom.content_warehouses (warehouse, services) VALUES ($1, $2)",
        warehouse,
        [m.as_json() for m in row.members],
    )
    await w.bump("", REGISTRY_KIND)
    return row


async def register_shard(
    w: Writing, kind: str, org: str, warehouse: str, database: str, target_bytes: int
) -> int:
    """Register a content shard, database `database` of registered warehouse `warehouse`:
    `pooled` with no org, or `dedicated` to its one `org`. A warehouse holds pooled shards or
    one org's dedicated shards, never both, and each of its shards has a database of its own.
    The new shard's id."""
    if kind not in SHARD_KINDS:
        raise ShardRefused(f"a shard is one of {', '.join(SHARD_KINDS)}")
    if (kind == "dedicated") != bool(org):
        raise ShardRefused("a dedicated shard names its one org, and a pooled one names none")
    if not _DATABASE.match(database) or target_bytes <= 0:
        raise ShardRefused("a shard needs a database name of a-z, 0-9, '_' and a target size")
    held = await w.conn.fetchval(
        "SELECT true FROM loom.content_warehouses WHERE warehouse = $1 FOR UPDATE", warehouse
    )
    if not held:
        raise ShardRefused("the warehouse is not registered")
    for other in await w.conn.fetch(
        "SELECT kind, org, database FROM loom.content_shards WHERE warehouse = $1", warehouse
    ):
        if other["database"] == database:
            raise ShardRefused("the warehouse already holds a shard in that database")
        if other["kind"] != kind:
            raise ShardRefused("a warehouse holds pooled or dedicated shards, never both")
        if kind == "dedicated" and other["org"] != org:
            raise ShardRefused("the warehouse holds another org's dedicated shards")
    shard = await w.conn.fetchval(
        "INSERT INTO loom.content_shards (org, shard, kind, warehouse, database, target_bytes) "
        "VALUES ($1, nextval('loom.content_shard_ids'), $2, $3, $4, $5) RETURNING shard",
        org,
        kind,
        warehouse,
        database,
        target_bytes,
    )
    await w.bump("", REGISTRY_KIND)
    return int(shard)


# The free capacity of each candidate shard, from per-namespace metering: a larger value has
# more room. None measured (an empty answer) places on the first candidate.
FreeCapacity = Callable[[Any, Sequence[Shard]], Awaitable[Mapping[int, float]]]


async def _unmetered(_conn: Any, _shards: Sequence[Shard]) -> Mapping[int, float]:
    return {}


_free_capacity: FreeCapacity = _unmetered


def use_free_capacity(read: FreeCapacity) -> None:
    global _free_capacity
    _free_capacity = read


_SHARD_COLUMNS = "shard, kind, org, warehouse, database, state, target_bytes"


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


async def _pick(conn: Any, org: str, named: int | None) -> Shard:
    """The shard a new namespace of `org` goes to: `named` when given, else the org's
    dedicated shard with the most free capacity, else the pooled one with the most, the
    first registered of them while none is metered. Never another org's dedicated shard."""
    if named is not None:
        row = await conn.fetchrow(
            f"SELECT {_SHARD_COLUMNS} FROM loom.content_shards WHERE shard = $1", named
        )
        if row is None:
            raise ShardRefused("the shard is not registered")
        shard = _shard(row)
        check_shard_for(shard, org)
        return shard
    rows = await conn.fetch(
        f"SELECT {_SHARD_COLUMNS} FROM loom.content_shards "
        "WHERE state = 'active' AND (org = $1 OR kind = 'pooled') ORDER BY shard",
        org,
    )
    shards = [_shard(r) for r in rows]
    candidates = [s for s in shards if s.kind == "dedicated"] or shards
    if not candidates:
        raise ShardRefused("no active content shard is registered")
    free = await _free_capacity(conn, candidates)
    return max(candidates, key=lambda s: (free.get(s.shard, -math.inf), -s.shard))


def check_shard_for(shard: Shard, org: str) -> None:
    """Refuse `shard` as a placement or a move target for a namespace of `org`: another org's
    dedicated shard, or one that takes no new namespace."""
    if shard.kind == "dedicated" and shard.org != org:
        raise ShardRefused("the shard is dedicated to another org")
    if shard.state != "active":
        raise ShardRefused("the shard takes no new namespace")


async def _org_id(conn: Any, org: str) -> tuple[int, bool]:
    """`org`'s numeric id, drawn for an org with none; and whether it was drawn now."""
    found = await conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org)
    if found is not None:
        return int(found), False
    drawn = await conn.fetchval(
        "INSERT INTO loom.content_orgs (org, org_id) "
        f"VALUES ($1, ($2::bigint << {ID_BITS}) | nextval('loom.content_org_ids')) "
        "ON CONFLICT (org) DO NOTHING RETURNING org_id",
        org,
        settings.cell_number,
    )
    if drawn is not None:
        return int(drawn), True
    # Another transaction drew it first and has committed: its row stands.
    return int(
        await conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org)
    ), False


_INSERT_ROW = (
    "INSERT INTO loom.content_namespaces (org, namespace, ns_id, shard, writer_buckets) "
    "VALUES ($1, $2, $3, $4, 1) ON CONFLICT (org, namespace) DO NOTHING RETURNING ns_id"
)


async def place(
    w: Writing, org: str, namespaces: Sequence[str], *, shard: int | None = None
) -> list[Entry]:
    """Make the directory row of each of `namespaces` of `org` that has none, in the
    transaction that creates them: a fresh `ns_id` (and `org_id` for an org with none), on
    `shard` or the shard `_pick` chooses, one writer bucket, and each bucket's lease row,
    released. Refuses ids the shard's `placement` already holds, which a rewound sequence
    would reissue. The rows made; their `placement` rows go in once the transaction
    commits (`insert_placement`)."""
    names = sorted(set(namespaces))
    have = {
        str(r["namespace"])
        for r in await w.conn.fetch(
            "SELECT namespace FROM loom.content_namespaces "
            "WHERE org = $1 AND namespace = ANY($2::text[])",
            org,
            names,
        )
    }
    new = [n for n in names if n not in have]
    if not new:
        return []
    org_id, drawn = await _org_id(w.conn, org)
    target = await _pick(w.conn, org, shard)
    ns_ids = [
        int(i)
        for i in await w.conn.fetchval(
            f"SELECT array_agg(($1::bigint << {ID_BITS}) | nextval('loom.content_ns_ids')) "
            "FROM generate_series(1, $2)",
            settings.cell_number,
            len(new),
        )
    ]
    from server.core import content_placement  # the shard side reads this module

    if await content_placement.holds(target, org_id if drawn else 0, ns_ids):
        raise ShardRefused("the shard already holds an id this cell issued again")
    made: list[Entry] = []
    for namespace, ns_id in zip(new, ns_ids, strict=True):
        ranges = one_entry(target.shard, 1)
        if await w.conn.fetchval(_INSERT_ROW, org, namespace, ns_id, _ranges_json(ranges)):
            made.append(Entry(org, namespace, org_id, ns_id, ranges, "active", 1, 1))
    if made:
        await leases.insert_released(w.conn, [n for e in made for n in e.lease_names()])
        await w.bump(org)
    return made


async def place_on_creation(conn: Any, org: str, namespaces: Sequence[str]) -> Any:
    """The creation hook (`server.core.namespace_creation`): `place` in the creating
    transaction, then, once it commits, the notices and the new rows' `placement` rows. A
    `placement` row that fails to go in is logged: the namespace's writer inserts it before
    its first batch, and a read finds the namespace empty meanwhile."""
    w = Writing(conn)
    made = await place(w, org, namespaces)

    async def committed() -> None:
        await pg_generations.notify(w.notices)
        if not made:
            return
        from server.core import content_placement

        try:
            await content_placement.insert_placement(made)
        except Exception as e:  # noqa: BLE001 — the writer inserts the row before its first batch
            log.warning("content directory: placement rows not inserted yet: %s", log_value(e))

    return committed


async def set_state(
    w: Writing,
    org: str,
    namespace: str,
    state: str,
    *,
    target: Sequence[ShardRange] = (),
) -> Entry:
    """Set a namespace's state: `moving` with its move's `target` entries, or `active`,
    `restoring` or `dropping`, which clear them. The row as written."""
    if state not in STATES or (state == "moving") != bool(target):
        raise ShardRefused("a moving row names its target entries, and no other row does")
    row = await w.conn.fetchrow(
        f"UPDATE loom.content_namespaces SET state = $3, target = $4, version = version + 1 "
        f"WHERE org = $1 AND namespace = $2 RETURNING {_ENTRY_COLUMNS}",
        org,
        namespace,
        state,
        _ranges_json(target),
    )
    if row is None:
        raise NamespaceNotPlaced("a content namespace has no directory row")
    await w.bump(org)
    return await _entry_of(w.conn, org, row)


async def renumber(w: Writing, org: str, namespace: str) -> tuple[Entry, Entry]:
    """A namespace erasure's Postgres step: the namespace takes a fresh `ns_id`, `active`, at
    its first generation, on the shards it had, with its buckets' lease rows released, so it
    is writable and empty at once. The old row and the new one; the old id's lease rows stay
    until its rows on the shards are gone (`forget_leases`)."""
    row = await w.conn.fetchrow(
        f"SELECT {_ENTRY_COLUMNS} FROM loom.content_namespaces "
        "WHERE org = $1 AND namespace = $2 FOR UPDATE",
        org,
        namespace,
    )
    if row is None:
        raise NamespaceNotPlaced("a content namespace has no directory row")
    old = await _entry_of(w.conn, org, row)
    fresh = await w.conn.fetchrow(
        "UPDATE loom.content_namespaces "
        f"SET ns_id = ($3::bigint << {ID_BITS}) | nextval('loom.content_ns_ids'), "
        "state = 'active', target = '[]', generation = 1, version = version + 1 "
        f"WHERE org = $1 AND namespace = $2 RETURNING {_ENTRY_COLUMNS}",
        org,
        namespace,
        settings.cell_number,
    )
    new = await _entry_of(w.conn, org, fresh)
    await leases.insert_released(w.conn, new.lease_names())
    await w.bump(org)
    return old, new


async def forget_leases(w: Writing, org_id: int, ns_id: int) -> None:
    """Delete every writer lease row of an `ns_id` whose rows on the shards are gone."""
    await leases.delete_rows(w.conn, f"{WRITER_LEASE}:{org_id}:{ns_id}:")


# -- reads --------------------------------------------------------------------------------

_ENTRY_COLUMNS = "namespace, ns_id, shard, target, state, generation, writer_buckets"
# One snapshot: the org's cache generation and id beside its rows of `$2`.
_READ_ORG = (
    "SELECT (SELECT generation FROM loom.cache_generations WHERE org = $1 AND kind = $3) AS g, "
    "(SELECT org_id FROM loom.content_orgs WHERE org = $1) AS org_id, "
    "n.namespace, n.ns_id, n.shard, n.target, n.state, n.generation, n.writer_buckets "
    "FROM (SELECT 1) AS one LEFT JOIN loom.content_namespaces AS n "
    "ON n.org = $1 AND n.namespace = ANY($2::text[])"
)
_CREATED = (
    "SELECT EXISTS (SELECT 1 FROM loom.namespaces WHERE org = $1 AND namespace = ANY($2::text[])) "
    "OR EXISTS (SELECT 1 FROM loom.knowledge_mirrors WHERE org = $1 AND mirror = ANY($2::text[]))"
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
    )


async def _entry_of(conn: Any, org: str, row: Mapping[str, Any]) -> Entry:
    org_id = await conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org)
    return _entry(org, int(org_id), row)


@dataclass
class _Org:
    """What this process read of an org: the cache generation the read began at, when that
    generation was last found current, and the rows it read."""

    generation: int
    checked_at: float
    org_id: int | None
    rows: dict[str, Entry]


# An org's entry holds only the namespaces read, so its size follows use. The rows hold no
# content: names and ids. A drop is a generation's move, so nothing expires.
_orgs: TtlCache[str, _Org] = TtlCache(math.inf, name="content.directory", maxsize=4096)


async def _read_org(org: str, names: Sequence[str]) -> _Org:
    rows = await pg.fetch(_READ_ORG, org, list(names), KIND)
    first = rows[0]
    org_id = None if first["org_id"] is None else int(first["org_id"])
    entries = {}
    for r in rows:
        if r["namespace"] is not None and org_id is not None:
            entries[str(r["namespace"])] = _entry(org, org_id, r)
    return _Org(int(first["g"] or 0), time.monotonic(), org_id, entries)


async def current(org: str, kind: str, generation: int, checked_at: float) -> float | None:
    """Whether what was read of (`org`, `kind`) at `generation`, last found current at
    `checked_at`, may still be served: the time it was found current, or None. A process
    whose listener was heard within the stale bound compares the generation it heard; any
    other reads the generation itself once `acl_watermark_poll_seconds` passed, and serves
    nothing past `acl_watermark_max_stale_seconds` without a good read."""
    now = time.monotonic()
    if grant_cache.fresh():
        return now if grant_cache.seen_generation(org, kind) <= generation else None
    if now - checked_at < settings.acl_watermark_poll_seconds:
        return checked_at
    try:
        found = await pg_generations.current(kind, org)
    except Exception as e:  # noqa: BLE001 — a failed poll keeps the entry until the stale bound
        log.warning("content directory: cannot read a cache generation: %s", log_value(e))
        return checked_at if now - checked_at <= settings.acl_watermark_max_stale_seconds else None
    return now if found == generation else None


async def _entries(org: str, names: Sequence[str]) -> _Org:
    """The org's entry holding a row for each of `names` that has one."""
    cached = _orgs.get(org)
    if cached is not None:
        checked = await current(org, KIND, cached.generation, cached.checked_at)
        if checked is None:
            cached = None
        else:
            cached.checked_at = checked
    missing = names if cached is None else [n for n in names if n not in cached.rows]
    if not missing:
        assert cached is not None
        return cached
    started = _orgs.generation
    read = await _read_org(org, missing)
    if cached is not None and read.generation == cached.generation:
        cached.rows.update(read.rows)
        cached.org_id = read.org_id
        read = cached
    _orgs.put(org, read, generation=started)
    return read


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
    namespace with no row raises NamespaceNotPlaced."""
    names = sorted(set(namespaces))
    if not names:
        return Resolution({})
    entry = await _entries(org, names)
    placed: dict[str, Entry] = {}
    left_out: list[str] = []
    unplaced: list[str] = []
    for name in names:
        row = entry.rows.get(name)
        if row is None:
            unplaced.append(name)
        elif row.state in LEFT_OUT:
            left_out.append(name)
        else:
            placed[name] = row
    if unplaced and await pg.fetchval(_CREATED, org, unplaced):
        raise NamespaceNotPlaced("a content namespace has no directory row")
    return Resolution(placed, tuple(left_out))


async def read_for_write(org: str, namespace: str) -> Entry:
    """A writer's read of its namespace's row, from Postgres and not the cache, at a lease
    take and at a `moved` answer: a `dropping` namespace refuses with ERASURE_RUNNING (409)
    until its erasure is acknowledged, a `restoring` one with 503 until its restore ends."""
    read = await _read_org(org, [namespace])
    row = read.rows.get(namespace)
    if row is None:
        raise NamespaceNotPlaced("a content namespace has no directory row")
    if row.state == "dropping":
        raise ErasureRunningError(
            "an erasure of this namespace is running: retry once it finishes (erasure.status)"
        )
    if row.state == "restoring":
        raise BackendUnavailableError(
            "this namespace is being restored: retry once the restore ends",
            reason="namespace_restoring",
            retry_after_s=30,
        )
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
    "(SELECT warehouse, services FROM loom.content_warehouses) AS w) AS warehouses"
)


def _warehouse(row: Mapping[str, Any]) -> Warehouse:
    members = tuple(
        Member(
            str(m["name"]),
            bool(m["inserts"]),
            bool(m.get("spare", False)),
            None if m.get("started_at") is None else float(m["started_at"]),
        )
        for m in row["services"]
    )
    return Warehouse(str(row["warehouse"]), members)


async def registry() -> _Registry:
    """Every shard and warehouse row, as this process last read them while still current."""
    cached = _registry.get("")
    if cached is not None:
        checked = await current("", REGISTRY_KIND, cached.generation, cached.checked_at)
        if checked is not None:
            cached.checked_at = checked
            return cached
    started = _registry.generation
    row = await pg.fetchrow(_READ_REGISTRY, REGISTRY_KIND)
    read = _Registry(
        int(row["g"] or 0),
        time.monotonic(),
        {s.shard: s for s in map(_shard, row["shards"])},
        {w.name: w for w in map(_warehouse, row["warehouses"])},
    )
    _registry.put("", read, generation=started)
    return read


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


async def shard(shard_id: int) -> Shard:
    return await _registered(
        lambda r: r.shards.get(shard_id), "a directory row names a content shard not registered"
    )


async def warehouse(name: str) -> Warehouse:
    return await _registered(
        lambda r: r.warehouses.get(name), "a content shard names a warehouse not registered"
    )


def _endpoint(name: str) -> tuple[str, int] | None:
    host, sep, port = name.rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        return None
    return host, int(port)


def endpoint(member: Member) -> tuple[str, int]:
    """A member's host and port."""
    found = _endpoint(member.name)
    if found is None:
        raise BackendUnavailableError("a content warehouse member has no host:port endpoint")
    return found
