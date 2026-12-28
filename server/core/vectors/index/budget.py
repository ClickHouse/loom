"""The vector index memory budget: every graph of the deployment counted at the bytes
ClickHouse's vector index cache holds for it, and the admission of each build against
that budget, an org's share of it and the builds in flight.

A graph counts at its loaded bytes: the cache's growth its build observed when it
loaded the graph (`observe`), else the allocator's block model of its parts
(`server/core/vectors/index/arena.py`). The budget is `vector_index_memory_budget_bytes`,
or 80% of the replica's `vector_similarity_index_cache_size` while that is unset; 0
switches every index off (`switched_off`), the rollback switch. Past the budget, or past
`vector_index_memory_org_share_max` of it for the build's org, a build that has filled
its index is held: it drops nothing, and the next pass tries again. An index that has
been ready keeps its room, so only builds that have never been ready are held. Each
index's pass weighs its builds against the other index's graphs as it read them when
it began (`Room`), so the two indexes' passes, which run apart, can together pass the
budget by the graphs one calls ready while the other runs.

The builds in flight are counted over the deployment's `build` rows: a `building` row of
an index that has never been ready holds a slot, and so does an `ivf` build that is
`clustering` or `verifying`, and the clusters build of a namespace whose graph is asked
for (`IndexState.asks_graph`: set to `hnsw`, or the class default's) in those states on
its `clusters` row (`clusters_in_flight`). Past
`vector_index_builds_in_flight`, or `vector_index_builds_in_flight_per_org` for its org,
a build with no partitions to drop waits `queued`. The bound is kept per pass: each
index's worker counts the rows it read when its pass began, so the passes of the two
indexes, which run apart, can each take the last slot. A build begun again from
partitions that hold copies (of a ready, held or failed index) takes no slot, so it can
pass the bound too: its drop answers a purge or an erasure. `admit` weighs one build
against the budget, its org's share and the builds in flight at once, for a caller that
begins a build itself; the set op asks `refusal` alone, since a build that waits for a
slot is no refusal. `refusal` receives three sums of the ready graphs' figures a spec,
never a row of each namespace.

The part counts answer whether more active parts fit one index or coded copy table
within its part budget (`part_room`), how many parts one org's partitions hold in a
graph table (`org_parts`), and which graph table a new build is placed in
(`server/core/vectors/index/placement.py`). A table's part budget is
`vector_index_part_budget`, or half the `max_parts_in_total` ClickHouse holds the table
to where that is less (`part_budget`): ClickHouse counts that limit per table, and the
other half is room for the parts the inserts of the namespaces placed in the table make
before merges join them. A clustered copy's band, the 8 partitions of its own, is
allocated by them (`allocate_band`). A table the build counts at 80% of its part budget
or more is logged once a process (`note_parts`). No insert reads them: a write is never
refused for the part budget.

Fail closed: a budget or a part count that cannot be read raises, and the caller builds
nothing.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from server.core import org_registry
from server.core.ch import own_write_reads
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError
from server.core.repo_base import _CHClient, _default_client
from server.core.schema import vector_index_ddl
from server.core.vectors.index import arena, ivf
from server.core.vectors.index import domain as vi
from server.core.vectors.index.classes import CLASS_TABLES, VectorClass
from server.core.vectors.index.domain import IndexSpec, IndexState
from server.settings import (
    VECTOR_BUDGET_SETTING,
    VECTOR_BUILDS_SETTING,
    VECTOR_ORG_BUILDS_SETTING,
    VECTOR_ORG_SHARE_SETTING,
    VECTOR_PART_BUDGET_SETTING,
    settings,
)

log = logging.getLogger(__name__)

# How a graph's loaded bytes were counted, as a `build` row's `detail` says.
OBSERVED: Final = "observed"
BLOCK_CAPACITY: Final = "block_capacity"
# The budget while vector_index_memory_budget_bytes is unset: this share of the cache.
# not a setting: the setting's unset value
DEFAULT_CACHE_SHARE: Final = 0.8
# An observed growth outside this band of the model is another load's or an eviction's,
# not this graph's: the model is kept and the disagreement counted.
# not a setting: it guards a measurement, not a policy
OBSERVE_BAND: Final = (0.8, 1.25)
# The share of a table's max_parts_in_total its part budget may take at most. The rest is
# room for the parts the inserts of the namespaces placed in the table make before merges
# join them, which no placement counts, so no insert meets TOO_MANY_PARTS.
# not a setting: it keeps the promise that no insert is refused for the part budget
MAX_PARTS_SHARE: Final = 0.5
# The seconds a process keeps a table's max_parts_in_total before it reads it again.
# not a setting: an ALTER of the table or a change of the server's MergeTree config
# changes it, and a pass this much later reads the change
MAX_PARTS_SECONDS: Final = 300.0

BUDGET_UNREADABLE: Final = (
    "The vector index memory budget could not be read: ClickHouse reports no vector index "
    "cache size. No index is built until it does."
)
WORK_UNREAD: Final = (
    "The orgs that take work could not be read, so the builds in flight are unknown. No "
    "build is admitted until they are read."
)
MAX_PARTS_UNREAD: Final = (
    "The part limit of a vector index table could not be read: ClickHouse names no such "
    "table. Nothing is placed in it until the limit is read."
)

INDEX_CACHE = (
    "SELECT toUInt64OrZero(value) AS bytes FROM system.server_settings "
    "WHERE name = 'vector_similarity_index_cache_size'"
)
# The vector index cache's bytes on each replica, named by its host.
_CACHE_BYTES = (
    "SELECT hostName() AS replica, value AS bytes FROM <source> "
    "WHERE metric = 'VectorSimilarityIndexCacheBytes'"
)
CACHE_BYTES = _CACHE_BYTES.replace("<source>", "system.metrics")
CACHE_BYTES_ALL_REPLICAS = _CACHE_BYTES.replace(
    "<source>", "clusterAllReplicas({cluster:String}, system.metrics)"
)
PART_ROWS = (
    "SELECT rows FROM system.parts WHERE database = currentDatabase() "
    "AND table = {table:String} AND name = {part:String} AND active"
)
PARTS = (
    "SELECT count() AS parts FROM system.parts "
    "WHERE database = currentDatabase() AND table = {table:String} AND active"
)
# What decides the max_parts_in_total ClickHouse holds a table to (`limit_of`): the
# table's engine, its own value as its `SETTINGS` clause names it ('' for none), and the
# server's defaults for a plain and for a Replicated MergeTree engine, the second built
# from the `<replicated_merge_tree>` section over `<merge_tree>`.
_LIMIT_ROWS = (
    "SELECT name AS table, engine, "
    "extract(engine_full, ' max_parts_in_total = ([0-9]+)') AS own, "
    "(SELECT toUInt64OrZero(value) FROM system.merge_tree_settings "
    "WHERE name = 'max_parts_in_total') AS plain, "
    "(SELECT toUInt64OrZero(value) FROM system.replicated_merge_tree_settings "
    "WHERE name = 'max_parts_in_total') AS replicated "
    "FROM system.tables WHERE <tables>"
)
# One table of Loom's database.
MAX_PARTS = _LIMIT_ROWS.replace(
    "<tables>", "database = currentDatabase() AND name = {table:String}"
)
# Several tables, for a client bound to another database than Loom's.
MAX_PARTS_OF = _LIMIT_ROWS.replace(
    "<tables>", "database = {loom_db:String} AND name IN {tables:Array(String)}"
)
# The banded partitions of a coded copy table that hold an active part.
BANDED_PARTITIONS = (
    "SELECT DISTINCT toUInt32OrZero(partition_id) AS partition FROM system.parts "
    "WHERE database = currentDatabase() AND table = {table:String} AND active "
    "AND toUInt32OrZero(partition_id) >= {first:UInt32}"
)
# The active parts of a graph table that hold an org's partitions, matched on the parts'
# own rows: a partition is one (org, namespace, model) and its `partition` text is the
# tuple's, so the org's begin with the text of the tuple (org, '') less its closing `'')`,
# `('acme',`, the org quoted as ClickHouse quotes the key. No row of the graph table is
# read, where a filter on its `org` column reads every granule of the org's partitions.
ORG_PARTS = (
    "WITH toString(tuple({org:String}, '')) AS org_head "
    "SELECT count() AS parts FROM system.parts WHERE database = currentDatabase() "
    "AND table = {table:String} AND active "
    "AND startsWith(partition, substring(org_head, 1, length(org_head) - 3))"
)
# The share of a graph table's own part budget at which it is logged as near it.
# not a setting: the alert on the parts gauge uses the same share
PARTS_NEAR_SHARE: Final = 0.8
# The planning time, in milliseconds, of a one-namespace graph read of a table that holds
# vector_index_part_budget's default in active parts, as ClickHouse counts it
# (`QueryPlanOptimizeMicroseconds`): what the default rests on, and the bound
# tests/integration/test_vector_index_part_budget.py holds a read to.
# not a setting: a measured figure, which no deployment tunes
PLANNING_MS_ESTIMATE: Final = 15
# The seconds a replica takes to load a graph table that holds vector_index_part_budget's
# default in active parts, each with its graph, as it loads every table after a restart:
# what the default rests on, and the bound the same test holds an `ATTACH` of such a
# table to. A restarted replica's graphs read as cold until a build pass warms them, so
# their namespaces read their fallback meanwhile (`server/core/vectors/index/warm.py`).
# not a setting: a measured figure, which no deployment tunes
LOAD_SECONDS_ESTIMATE: Final = 10

# A graph's place in the budget: (index table, org, namespace, scope), the scope '' of
# a namespace's build (`IndexState.scope`).
GraphKey = tuple[str, str, str, str]


def graph_model_bytes(part_rows: Iterable[int], dim: int, cls: VectorClass) -> int:
    """The loaded bytes of a partition's graphs, one per part, at the quantization and
    the connectivity the index tables of class `cls` declare for `dim`-wide vectors."""
    return _model_bytes(part_rows, dim, vector_index_ddl.quantization(dim, cls))


def _model_bytes(part_rows: Iterable[int], dim: int, quantization: str) -> int:
    return sum(
        arena.model_bytes(rows, dim, quantization, vector_index_ddl.MAX_CONNECTIONS)
        for rows in part_rows
    )


async def loaded_bytes(table: str, part: str, *, ch: _CHClient | None = None) -> int:
    """One active part's graph at the model, from its rows and the width and the
    quantization the table's index declares; 0 for no such part or a table that declares
    no index. `table` is named without its database, as the system tables name it."""
    client = ch or _default_client()
    row = await client.query_one(PART_ROWS, {"table": table, "part": part})
    if row is None:
        return 0
    declared = await client.query_one(
        vector_index_ddl.DECLARED, {"table": table, "name": vector_index_ddl.INDEX_NAME}
    )
    if declared is None:
        return 0
    type_full = str(declared["type_full"])
    width = vector_index_ddl.declared_width(type_full)
    quantization = vector_index_ddl.declared_quantization(type_full)
    return _model_bytes([int(row["rows"])], width, quantization) if width else 0


def switched_off() -> bool:
    """Whether every index is turned off for the deployment: the budget is 0. No writer
    then writes an index row and no search reads an index, and the index builds drop
    every partition."""
    return settings.vector_index_memory_budget_bytes == 0


async def index_cache_bytes(*, ch: _CHClient | None = None) -> int:
    """ClickHouse's `vector_similarity_index_cache_size`; 0 when it reports none."""
    row = await (ch or _default_client()).query_one(INDEX_CACHE)
    return int((row or {}).get("bytes") or 0)


async def limit_bytes(*, ch: _CHClient | None = None) -> int:
    """The budget in bytes: the setting, or 80% of the replica's cache while it is
    unset. Raises when the cache size cannot be read: a protective limit fails closed."""
    explicit = settings.vector_index_memory_budget_bytes
    if explicit is not None:
        return explicit
    cache = await index_cache_bytes(ch=ch)
    if cache <= 0:
        raise BackendUnavailableError(BUDGET_UNREADABLE, operation="vector_index.budget")
    return int(DEFAULT_CACHE_SHARE * cache)


def loads_graph(state: IndexState) -> bool:
    """Whether the state's graph takes room in the cache: a build or a move to another
    method keeps it serving (`IndexState.serving_graph`), or it is asked for
    (`IndexState.asks_graph`) and its index is ready, or has been and is catching up, or
    the budget admitted the build's own graphs (`IndexState.admitted`). An index that
    has been ready keeps its graph while it catches up; a build begun again drops the
    time it was first ready."""
    if state.serving_graph() is not None:
        return True
    return state.asks_graph() and (
        state.build == vi.READY or vi.READY_AT in state.ages_ms or state.admitted()
    )


def ready_graphs(spec: IndexSpec, states: Iterable[IndexState]) -> dict[GraphKey, int]:
    """The loaded bytes of the spec's graphs that take room in the cache (`loads_graph`),
    as each build last recorded them (`IndexState.room_bytes`): the graph a search reads,
    and beside the graph a build keeps serving that build's own graphs once the budget
    admitted them, since both are loaded until the swap."""
    return {
        (spec.index_table, s.org, s.namespace, s.scope): s.room_bytes()
        for s in states
        if loads_graph(s)
    }


@dataclass(frozen=True)
class Room:
    """What one admission decision reads: the budget in bytes, and the loaded bytes of
    every graph a search may load."""

    limit: int
    graphs: Mapping[GraphKey, int]

    def refusal(self, org: str, own: GraphKey, need: int) -> str | None:
        """The setting a graph of `need` bytes at `own` would pass, by its own name: the
        budget, or the org's share of it; None when it fits. `own`'s current bytes are
        replaced, not added."""
        total = mine = need
        for key, held in self.graphs.items():
            if key != own:
                total += held
                if key[1] == org:
                    mine += held
        return _passed(self.limit, total, mine)


def _passed(limit: int, total: int, mine: int) -> str | None:
    """The setting that `total` loaded bytes of the deployment's graphs, `mine` of them
    one org's, pass, by its own name: the budget, then the org's share of it; None
    within both. At budget 0 every graph passes it."""
    if limit == 0 or total > limit:
        return VECTOR_BUDGET_SETTING
    if mine > settings.vector_index_memory_org_share_max * limit:
        return VECTOR_ORG_SHARE_SETTING
    return None


@dataclass
class Flights:
    """The builds in flight now: the deployment's and each org's."""

    total: int = 0
    by_org: Counter[str] = field(default_factory=Counter)

    def wait(self, org: str) -> str | None:
        """The setting a new build of `org` waits for, by its own name; None when a slot
        is free. The org's own bound is named first: while its builds hold its slots the
        answer does not change with the other orgs' builds. A per-org bound above the
        deployment's is legal: the deployment's then binds."""
        if self.by_org[org] >= settings.vector_index_builds_in_flight_per_org:
            return VECTOR_ORG_BUILDS_SETTING
        if self.total >= settings.vector_index_builds_in_flight:
            return VECTOR_BUILDS_SETTING
        return None

    def take(self, org: str) -> None:
        self.total += 1
        self.by_org[org] += 1


def in_flight(state: IndexState) -> bool:
    """Whether the build holds a slot: it is building a graph that has never been
    ready, or training, filling or checking the clusters of an `ivf` copy. A ready
    index catching up holds none: it serves while it catches up. Nor does the check of
    a move to a scan or to clusters (`IndexState.move`), a `verifying` move to `ivf`
    included: it runs in what is left of each pass's budget, over as many passes as it
    takes."""
    if state.move() is not None:
        return False
    if state.method == vi.IVF:
        return clusters_in_flight(state.build)
    return state.asks_graph() and state.build == vi.BUILDING and vi.READY_AT not in state.ages_ms


def clusters_in_flight(value: str) -> bool:
    """Whether a clusters build holds a slot, by the `value` of the row that keeps its
    progress (an `ivf` build's `build` row, the `clusters` row of a namespace whose
    graph is asked for): while it trains, fills or is checked."""
    return value in (vi.CLUSTERING, vi.VERIFYING)


def flights(states: Iterable[IndexState]) -> Flights:
    """The builds in flight among `states`."""
    found = Flights()
    for state in states:
        if in_flight(state):
            found.take(state.org)
    return found


@dataclass(frozen=True)
class BuildRequest:
    """A graph build of `rows` vectors of `dim` dimensions, for the index of class `cls`
    of a namespace."""

    org: str
    namespace: str
    cls: VectorClass
    rows: int
    dim: int

    @property
    def graph(self) -> GraphKey:
        """The graph's place in the budget: the class's graph table, of the namespace's
        build (scope '')."""
        return (CLASS_TABLES[self.cls][0].graph[0], self.org, self.namespace, "")


@dataclass(frozen=True)
class Weight:
    """What a change of one namespace's graph is weighed against: the budget in bytes,
    and the loaded bytes of the graphs a search may load, of the deployment, of the
    namespace's org and of the namespace's own graphs, which the change replaces."""

    limit: int
    deployment: int
    org: int
    own: int

    def passed(self, need: int) -> str | None:
        """The setting the namespace's graph or router at `need` loaded bytes would
        pass, by its own name: the budget, then the org's share of it; None within both.
        At budget 0 every one passes, one of no bytes too; any other budget fits one of
        no bytes, which loads nothing, however far the ready graphs passed it."""
        if not need:
            return _passed(self.limit, 0, 0)
        return _passed(self.limit, self.deployment - self.own + need, self.org - self.own + need)


async def weigh(
    org: str,
    namespace: str,
    own_table: str,
    *,
    specs: Sequence[IndexSpec],
    scope: str = "",
    rebuilt: Collection[str] = (),
    ch: _CHClient | None = None,
) -> Weight:
    """The budget and the graphs of every index of the deployment (`specs`, as the
    planes hand them: core imports no plane) a change of the graph in `own_table` of
    `namespace`, or of its `scope` where that index builds its scopes apart, is weighed
    against. The namespace's graphs in the `rebuilt` index tables, which the change
    builds again too, count as its own beside the scope's: the change replaces them.
    Each spec's statement (`state.graph_bytes_held`) answers a fixed-size result, three
    sums of the graphs a search may load, of the deployment, the org and the build unit,
    and no namespace's row. Raises when the budget cannot be read."""
    from server.core.vectors.index import state as index_state  # it imports this module

    limit = await limit_bytes(ch=ch)
    deployment = mine = own = 0
    with own_write_reads():
        for spec in specs:
            unit = scope if spec.index_table == own_table else ""
            held = await index_state.graph_bytes_held(spec, org, namespace, scope=unit, ch=ch)
            deployment += held.deployment
            mine += held.org
            if spec.index_table == own_table or spec.index_table in rebuilt:
                own += held.namespace
    return Weight(limit, deployment, mine, own)


async def refusal(
    build: BuildRequest, *, specs: Sequence[IndexSpec], ch: _CHClient | None = None
) -> str:
    """The setting the graph of `build` would pass, by its own name: the budget or the
    org's share of it, beside the graphs of every index of the deployment (`weigh`); ''
    when it fits. At budget 0 every graph is refused, one of no rows too; any other
    budget fits a graph of no rows, which reads no other graph. Raises when the budget
    cannot be read."""
    need = graph_model_bytes([build.rows], build.dim, build.cls)
    if not need:
        return _passed(await limit_bytes(ch=ch), 0, 0) or ""
    own_table, org, namespace, _ = build.graph
    weight = await weigh(org, namespace, own_table, specs=specs, ch=ch)
    return weight.passed(need) or ""


@dataclass(frozen=True)
class Admission:
    """One build's admission: refused (`ok` and `queued` false) past the budget or the
    org's share, queued past the builds in flight, admitted otherwise. `limit` names the
    setting that refuses or queues it. Truthy when admitted."""

    ok: bool
    queued: bool
    limit: str | None

    def __bool__(self) -> bool:
        return self.ok


async def admit(
    build: BuildRequest, *, specs: Sequence[IndexSpec], ch: _CHClient | None = None
) -> Admission:
    """The admission of a build its caller begins itself: `refusal`, then the builds in
    flight of the orgs that take work. A caller that only asks whether the graph would
    fit, as the set op does, reads `refusal` alone. Raises when the budget cannot be
    read, and when the orgs that take work (`org_registry.work_refused`) cannot be: the
    builds in flight are then unknown."""
    from server.core.vectors.index import state as index_state  # it imports this module

    if refused := await refusal(build, specs=specs, ch=ch):
        return Admission(False, False, refused)
    working = await org_registry.work_refused()
    if working is None:
        raise BackendUnavailableError(WORK_UNREAD, operation="vector_index.admit")
    states: list[IndexState] = []
    with own_write_reads():
        for spec in specs:
            states += await index_state.budget_states(spec, ch=ch)
    wait = flights(s for s in states if org_registry.takes_work(s.org, working)).wait(build.org)
    return Admission(wait is None, wait is not None, wait)


async def _cache_bytes(ch: _CHClient) -> dict[str, int] | None:
    """The vector index cache's bytes on each replica the read reaches, by host; None
    when the read fails, which keeps the model."""
    try:
        if settings.ch_cluster:
            rows = await ch.query_all(
                CACHE_BYTES_ALL_REPLICAS,
                params={"cluster": settings.ch_cluster},
                settings={"skip_unavailable_shards": 1},
            )
        else:
            rows = await ch.query_all(CACHE_BYTES)
    except Exception as e:  # noqa: BLE001 — an unread cache metric keeps the model, never fails a build
        log.warning("vector index cache bytes unread; the model counts: %s", error_summary(e))
        return None
    return {str(r["replica"]): int(r["bytes"]) for r in rows}


# Observed growths outside OBSERVE_BAND since this process started, by index table;
# `loom.vector_index.loaded_bytes_disagreed_total` exports them. Read on the metric
# reader's thread.
_DISAGREED: Counter[str] = Counter()
_DISAGREED_LOCK = threading.Lock()


def disagreed() -> dict[str, int]:
    """The observed growths this process kept the model over, by index table."""
    with _DISAGREED_LOCK:
        return dict(_DISAGREED)


async def observe(
    probe: Callable[[], Awaitable[str]],
    modelled: int,
    *,
    index: str,
    ch: _CHClient | None = None,
) -> int | None:
    """The growth of the vector index cache that `probe`'s load caused on the replica
    it reached, as `probe` names it: the cache's bytes on that replica before and after
    it, compared by host name. None when either read fails or misses that replica, or
    the growth is not positive (the graphs were loaded already), and None, counted
    against `index`, when the growth falls outside OBSERVE_BAND of `modelled`. A
    failing `probe` raises."""
    client = ch or _default_client()
    before = await _cache_bytes(client)
    if before is None:
        return None
    replica = await probe()
    after = await _cache_bytes(client)
    if after is None or replica not in before or replica not in after:
        return None
    grown = after[replica] - before[replica]
    if grown <= 0:
        return None
    low, high = OBSERVE_BAND
    if not low * modelled <= grown <= high * modelled:
        with _DISAGREED_LOCK:
            _DISAGREED[index] += 1
        return None
    return grown


# --- The part counts ---


async def parts_used(table: str, *, ch: _CHClient | None = None) -> int:
    """The active parts of `table`, named without its database. Raises when unread."""
    row = await (ch or _default_client()).query_one(PARTS, {"table": table})
    return int((row or {}).get("parts") or 0)


# Each table's max_parts_in_total as this process last read it, and when (monotonic).
_MAX_PARTS: dict[str, tuple[float, int]] = {}


def limit_of(engine: str, own: str, plain: int, replicated: int) -> int:
    """The max_parts_in_total of a table whose `MAX_PARTS` row reads `engine`, `own`,
    `plain` and `replicated`: its own, else the server's default for its engine; 0 is
    none."""
    if own:
        return int(own)
    return replicated if engine.startswith("Replicated") else plain


def budget_of(limit: int) -> int:
    """The part budget of a table held to `limit` max_parts_in_total (0 for none):
    vector_index_part_budget, or `MAX_PARTS_SHARE` of the limit where that is less."""
    configured = settings.vector_index_part_budget
    return min(configured, int(MAX_PARTS_SHARE * limit)) if limit else configured


async def max_parts(table: str, *, ch: _CHClient | None = None) -> int:
    """The max_parts_in_total ClickHouse applies to `table` (named without its database),
    from `MAX_PARTS` (`limit_of`); 0 for none. Kept for `MAX_PARTS_SECONDS`. Raises when
    unread, and when ClickHouse names no such table."""
    now = time.monotonic()
    kept = _MAX_PARTS.get(table)
    if kept is not None and now - kept[0] < MAX_PARTS_SECONDS:
        return kept[1]
    row = await (ch or _default_client()).query_one(MAX_PARTS, {"table": table})
    if row is None:
        raise BackendUnavailableError(MAX_PARTS_UNREAD, operation="vector_index.part_budget")
    limit = limit_of(
        str(row.get("engine") or ""),
        str(row.get("own") or ""),
        int(row.get("plain") or 0),
        int(row.get("replicated") or 0),
    )
    _MAX_PARTS[table] = (now, limit)
    return limit


async def part_budget(table: str, *, ch: _CHClient | None = None) -> int:
    """The active parts `table`, named without its database, may take (`budget_of` its
    `max_parts`). Raises when the limit cannot be read."""
    return budget_of(await max_parts(table, ch=ch))


async def table_parts(spec: IndexSpec, table: str, *, ch: _CHClient | None = None) -> int:
    """The active parts of `table`, one of the spec's graph tables (`parts_used`).
    Raises when unread."""
    return await parts_used(spec.checked_table(table).removeprefix("loom."), ch=ch)


async def table_budget(spec: IndexSpec, table: str, *, ch: _CHClient | None = None) -> int:
    """The part budget of `table`, one of the spec's graph tables (`part_budget`).
    Raises when unread."""
    return await part_budget(spec.checked_table(table).removeprefix("loom."), ch=ch)


# The graph tables the build last counted at or past `PARTS_NEAR_SHARE` of their part
# budget: a table is logged once when it crosses it, and again only after it fell back
# under.
_NEAR: set[str] = set()


def note_parts(parts: Mapping[str, int], budgets: Mapping[str, int]) -> None:
    """Log a warning naming each graph table of `parts` (table -> active parts, as the
    build counted them to place an index) first counted at or past `PARTS_NEAR_SHARE`
    of its part budget (`budgets`, table -> active parts), with its parts and the budget;
    once a process until the table falls back under."""
    for table, n in parts.items():
        limit = budgets[table]
        if n < PARTS_NEAR_SHARE * limit:
            _NEAR.discard(table)
        elif table not in _NEAR:
            _NEAR.add(table)
            log.warning(
                "vector index table %s near its part budget: %s of %s active parts",
                table,
                n,
                limit,
            )


async def org_parts(spec: IndexSpec, table: str, org: str, *, ch: _CHClient | None = None) -> int:
    """The active parts of `table`, one of the spec's graph tables, that hold the org's
    partitions. Raises when unread."""
    name = spec.checked_table(table).removeprefix("loom.")
    row = await (ch or _default_client()).query_one(ORG_PARTS, {"table": name, "org": org})
    return int((row or {}).get("parts") or 0)


async def part_room(table: str, extra: int, *, ch: _CHClient | None = None) -> str | None:
    """None when `extra` more active parts fit `table`, named without its database,
    within its part budget (`part_budget`); else the setting they would pass, by its own
    name. A count or a limit that cannot be read raises: the caller allocates nothing."""
    if await parts_used(table, ch=ch) + extra > await part_budget(table, ch=ch):
        return VECTOR_PART_BUDGET_SETTING
    return None


async def allocate_band(
    copy_table: str, *, held: Collection[int], ch: _CHClient | None = None
) -> tuple[int, str | None]:
    """A band base for one more clustered scope of `copy_table` (named without its
    database), or (0, the setting it would pass). `held` is the band every scope of
    the table holds now. Every held band and the new one keep room for their 8
    partitions beside the table's active parts, within its part budget (`part_room`).
    The band is the lowest of 64, 72, 80, ... that no scope holds and whose partitions
    hold no active part, so a band an erased namespace left is reused once its parts are
    gone. A count or a limit that cannot be read raises: the scope is clustered no
    further this pass."""
    client = ch or _default_client()
    limit = await part_room(copy_table, (len(held) + 1) * ivf.BAND_PARTITIONS, ch=client)
    if limit is not None:
        return 0, limit
    rows = await client.query_all(
        BANDED_PARTITIONS, params={"table": copy_table, "first": ivf.SHARED_BUCKETS}
    )
    first, width = ivf.SHARED_BUCKETS, ivf.BAND_PARTITIONS
    taken = set(held) | {int(r["partition"]) - (int(r["partition"]) - first) % width for r in rows}
    band = first
    while band in taken:
        band += width
    return band, None


# --- What the build passes of this process read, for the gauges ---


@dataclass(frozen=True)
class Levels:
    """What one build pass of an index read: the budget (None when unread), the loaded
    bytes of every index's graphs (None when the pass read none: it had no namespace to
    build) and of its own, and its queued and held builds."""

    limit: int | None
    used: int | None
    loaded: int
    queued: int
    held: int
    at: float = field(default_factory=time.monotonic)


# A process reports an index's levels for this long after its pass read them: one whose
# worker moved to another process stops reporting stale ones.
# not a setting: past a pass interval and the longest pass
LEVELS_FRESH_SECONDS: Final = 900.0
_LEVELS: dict[str, Levels] = {}
_LEVELS_LOCK = threading.Lock()


def record_levels(index: str, levels: Levels) -> None:
    with _LEVELS_LOCK:
        _LEVELS[index] = levels


def levels() -> dict[str, Levels]:
    """The levels of each index table whose build pass ran here lately."""
    now = time.monotonic()
    with _LEVELS_LOCK:
        return {k: v for k, v in _LEVELS.items() if now - v.at < LEVELS_FRESH_SECONDS}


# When this process's last pass counted the fresh tiers of the clustered copies, and the
# largest by class (`vector_ivf_maintenance`).
_fresh_rows: tuple[float, dict[str, int]] | None = None


def record_fresh_rows(largest: Mapping[str, int]) -> None:
    global _fresh_rows
    with _LEVELS_LOCK:
        _fresh_rows = (time.monotonic(), dict(largest))


def fresh_rows() -> dict[str, int]:
    """The largest fresh tier of a clustered copy by class, as a pass here counted them
    lately; none when no pass ran here within `LEVELS_FRESH_SECONDS`."""
    with _LEVELS_LOCK:
        held = _fresh_rows
    if held is None or time.monotonic() - held[0] >= LEVELS_FRESH_SECONDS:
        return {}
    return dict(held[1])


def reset_levels() -> None:
    """Tests only."""
    global _fresh_rows
    with _LEVELS_LOCK:
        _LEVELS.clear()
        _fresh_rows = None
    with _DISAGREED_LOCK:
        _DISAGREED.clear()
    _MAX_PARTS.clear()
    _NEAR.clear()
