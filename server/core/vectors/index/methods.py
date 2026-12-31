"""The vector search method of a (vector class, namespace, scope), as a reader resolves
it from the state rows.

A method is `exact` (a full-precision scan), `codes_first` (a scan of the Quantized
codes, rescored at full precision), `hnsw` (a graph index) or `ivf` (clustered codes).
A scope with no `method` row takes its class's default, a platform setting; a scope
with a row takes the row's method. Each class's state table holds no other class's
slots (`classes.CLASS_TABLES`), so the namespace-wide scope of every class keeps the
bare slot names the build reads and writes (`method`, `build`, ...); every other scope
is `<kind>/<class>/<scope>`, and the per-class kinds are `<kind>/<class>`. A scope can
hold `/` (a branch name), so a reader looks a slot name up whole; `scopes_of` alone cuts
one, after its kind and class, which hold none.

`method_for` reads every value a newer build may store and serves what this build can:

- a method this build does not serve for the class (`SERVED`: `ivf` is served for
  documents and memory) reads as the scope's scan method (`scope_scan`, the class's
  but for a derived shadow) and names `method_not_served`; any other string reads as
  the scan and names `unknown_method`;
- a stored `brute_force`, the word `knowledge.vector_search_set` writes for a scan,
  reads as the scope's scan method;
- a stored `default` is a cleared override: the scope's default (`scope_default`, the
  class default but for a derived shadow), with no fallback to the namespace-wide row;
- a row the upgrade wrote (`state.SlotValues.by_upgrade`) reads as any other but for its
  source, `upgrade`: a namespace from before the staging build that keeps its scan
  (`server/knowledge/app/vector_index_upgrade.py`);
- `codes_first` on a table without a Quantized codec reads as `exact`;
- `hnsw` serves once its `build` row says `ready`, and the scan serves until then,
  unless the build keeps the graph it replaces serving until it moves its own parts in
  (`state.SlotValues.serving_graphs`). The memory scopes `private` and `shared` are build
  units of their own (`IndexSpec.scopes`): each reads its own `build` row, of the build
  of its partitions of the graph table. A conversation's agent scopes (`agent:<agent>`)
  read the namespace-wide `build` row, since one build of the namespace fills every
  agent's partition. A scope whose `hnsw` is the class default has a build only once its
  graph is asked for (`state.SlotValues.graphs`): a document namespace's discovery
  queues it past the graph minimum, and a set of the class default over another method
  queues it at once. An agent scope of the class default reads the namespace-wide graph
  once the namespace-wide `method` row says `hnsw`, whose build fills its partition
  (`_namespace_graph`). Until then the scan serves, and a document namespace reads phase
  `below_minimum`, or `queued` while the discovery's row lists it past the minimum with
  its back-fill unsettled (`state.SlotValues.waiting`) or its graph past the memory
  budget (`state.SlotValues.over_budget`). A memory scope and a code store get no such
  graph, and read `default_not_built` as any other scope does. A graph of a class whose
  copy holds every namespace's rows (documents, `WHOLE_COPY_CLASSES`), set or the class
  default's, whose copy holds the class's scan threshold's rows and is not clustered and
  verified waits for those clusters (`clustered_enough`), so a search its graph cannot
  serve reads the probed clusters, never every row, unless it served when its
  namespace's first clusters build was queued: that graph keeps serving through every
  later reset and rebuild. A waiting graph's scope serves the scan, in its clusters
  build's phase (`clusters_phase`), with the reason `copy_not_clustered`;
- `ivf` serves at the generation its `generation` row names, or, with none, as one
  cluster, a scan of the whole coded copy. Its phase is its `build` row's. The memory
  copies hold the rows of the namespaces with an `ivf` scope alone, filled by the
  namespace's one `ivf` build, so a memory scope serves `ivf` only once its `build` row
  is the `ivf` build's own and `ready` (`state.SlotValues.clustered`), and the scan
  until then. A memory scope whose `ivf` is the class default serves it only while a
  scope's row asks for that build (`_copy_asked`): with none, no write copies into the
  copy and the build's sweep deletes it, so the scan serves, with the reason
  `default_not_built`. Its `build` and `generation` rows are those of its clusters'
  build scope (`build_scope`): the memory scopes `private` and `shared` read the
  namespace-wide ones, since one `ivf` build of the namespace fills its copy with both
  scopes' rows and one generation clusters both. A scope of any other class whose `ivf`
  is the class default is served by the class's scan, as a search reads it: searches
  route by no cluster, and no build reads the default;
- a move of the documents namespace-wide scope to `exact`, `codes_first` or `ivf`
  keeps the method it moves from serving until the index build's check of it passes
  (`state.SlotValues.moves`): queued, verifying or failed, its `build` row names what
  serves, the graph it moves from only while the row keeps that graph's figures
  (`domain.kept_graph`, `state.SlotValues.serving_graphs`), the scan otherwise. A move
  of any other scope serves at once: no build checks it;
- a derived shadow (`naming.shadow_of`) is read under its target's scope `derived`
  (`state_address`), which takes a scan or clusters: it reads no namespace-wide row,
  takes the scan that ranks the shadow's rows (`shadow_scan`) whatever the class
  default, and serves that scan for a graph a newer build may store
  (`method_not_served`), since a graph cannot apply the per-reader label predicate a
  shadow's rows are read through. Its `ivf` is clusters trained within each label set
  of the shadow's rows in the documents copy, its `build` and `generation` rows the
  scope's own (`SHADOW_BUILD_SLOT`, `SHADOW_GENERATION_SLOT`), and it serves as the
  documents' does: by the generation its row names, or as one cluster, the reader's
  label sets read whole, before one serves. Memory's is clusters trained within each
  label set of the shadow's rows in `loom.memory_ivf`, which serve, as a memory scope's
  do, only once its `build` row is the `ivf` build's own and `ready` under the target's
  current reset (`state.SlotValues.clustered`), the scan until then
  (`server/memory/app/shadow_clusters.py`);
- the memory scope `chunks` has no `method` row: it is configured with
  `classes.chunks_method` of the two memory scopes, from the source of the one that
  names it (`private` on a tie), a scope whose `hnsw` or `ivf` builds nothing ranking
  as its scan while the other's builds. Its `hnsw` is the chunk graph's, built while
  either scope's method row, or the namespace's it falls back to, says `hnsw`, and its
  `ivf` the chunk copy's (`loom.memory_chunk_ivf`), built while neither says `hnsw` and
  one says `ivf`; each is read by its own `build` row (`build/memory/chunks`), its `ivf`
  by its own `generation` row too. Any other method is served as its table's scan
  (`scan_method`), which the chunk leg reads whatever the method.

What a graph scope of documents reads while its graph cannot serve a search is its
`fallback` row's choice, else the deployment's `vector_graph_fallback` (`fallback_of`):
`copy`, the coded copy, through its clusters once its `generation` row names a verified
generation, or `exact`, a full-precision scan. Every other class reads its exact path.

So a replica of this build returns correct results while a newer one moves a scope to a
method this build does not know. A writer of a slot this module names, or of a method
other than `hnsw` and `brute_force`, waits for `machines.fleet_at(ch,
METHOD_SLOTS_MIGRATION)`, so no replica that predates these readers serves beside it.

`switch` writes a scope's `method` row and the `queued` build row a change asks for
(`knowledge.vector_search_set`), after `plan` read what the change writes, the figures
of a graph a move away from it keeps serving among them, and `set_fallback` its
`fallback` row; the only other writer of a `method` row is the upgrade, for a namespace
that holds none. A `queued` row is also written by the build's discovery, which asks for
the graph of a namespace past the graph minimum
(`server/knowledge/app/vector_index_discovery.py`), and by the index build, for a build
that waits for a slot and for a move whose row was lost (`build.requeue_move`).
`classes_present`, `shadow_classes` and `scopes_of` are what the status reads to list a
namespace's classes and scopes.

A memory scope's set writes that scope's rows alone: a reset of its own before a queued
graph, its queued build row and its method row. A set of `ivf` queues the namespace's
one `ivf` build instead, on the namespace-wide `build` row (`build_scope`), unless the
other scope already reads `ivf` and that build did not fail (`Switch.namespace_copy`).
A namespace-wide memory `method` row an admin wrote before stays the override of a scope
with no row of its own, for its search and for its build (`method_from`,
`state.build_state_sql`); no set writes it.

Memory's write-time conflict check reads `method_for` to pick its candidate read, and
memory search's vector leg (`memory_vector_leg.plan_leg`) to pick its read of a scope.
The document read plan (`vector_index_read.plan`) reads the org's slots once and ranks
each namespace of a search by `method_from` over them. A build begins only for a build
unit whose graph is asked for (`domain.asks_graph`: its `method` row, or the
namespace-wide one it reads, says `hnsw`, or it holds a graph's build with no override)
or for a namespace where a scope's row says `ivf` (`domain.asks_clusters`), so a scope
whose default `hnsw` no build is asked for is ranked by its scan, and so is a document
namespace whose `ivf` is the class default. A memory scope whose `ivf` is the class
default reads the namespace's copy while the other scope's row asks for its build,
which fills the copy with both scopes' rows, and its scan otherwise.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Final, Literal, TypeGuard, get_args

from server.core.naming import (
    is_mirror_name,
    is_reserved_name,
    is_shadow,
    shadow_of,
    target_of,
)
from server.core.repo_base import _CHClient, _default_client
from server.core.schema.vector_codec_ddl import CODED_TABLES
from server.core.vectors import codes_state
from server.core.vectors.index import domain as vi
from server.core.vectors.index import ivf, state, thresholds
from server.core.vectors.index.classes import (
    CHUNKS_SCOPE,
    CLASS_TABLES,
    DERIVED_SCOPE,
    MEMORY_SCOPES,
    SHADOWED_CLASSES,
    SHADOWED_TABLES,
    VECTOR_CLASSES,
    WHOLE_COPY_CLASSES,
    Method,
    VectorClass,
    chunks_method,
    scanned_columns,
)
from server.settings import settings

METHODS: Final[tuple[Method, ...]] = get_args(Method)
MethodPhase = Literal[
    "ready",
    "queued",
    "building",
    "verifying",
    "held",
    "failed",
    "backfilling",
    "clustering",
    "warming",
    "below_minimum",
]
SlotKind = Literal[
    "method",
    "build",
    "table",
    "generation",
    "band",
    "copy",
    "fallback",
    "clusters",
    "maintenance",
    "recentre",
    "upgrade",
    "discovery",
    "reset",
    "purge",
    "purge_due",
]

# The migration that adds `vector_class` to the state table: a writer of a slot this
# module names, or of a method other than `hnsw` and `brute_force`, waits for
# `machines.fleet_at(ch, METHOD_SLOTS_MIGRATION)`. tests/unit/test_vector_methods.py
# ties it to the file.
METHOD_SLOTS_MIGRATION: Final = 271

# What this build serves per class. A configured method outside it reads as the scan.
SERVED: Final[Mapping[VectorClass, frozenset[Method]]] = MappingProxyType(
    {
        **{c: frozenset({"exact", "codes_first", "hnsw"}) for c in VECTOR_CLASSES},
        "documents": frozenset({"exact", "codes_first", "hnsw", "ivf"}),
        "memory": frozenset({"exact", "codes_first", "hnsw", "ivf"}),
    }
)
# The table of the memory scope `chunks`, whose graph is the chunk index's
# (`memory.domain.vector_index.MEMORY_CHUNK_INDEX`, whose `build` row is
# `build/memory/chunks`) and whose scan its leg reads otherwise.
_CHUNKS_TABLE: Final = CLASS_TABLES["memory"][1].base
# The scopes whose graph indexes a base table other than their class's first.
_SCOPE_BASES: Final = {("memory", CHUNKS_SCOPE): _CHUNKS_TABLE}
# The scopes of a class whose index follows the class's scope build units
# (`IndexSpec.follows`): the chunk index follows the memory scopes.
_FOLLOWERS: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType({"memory": (CHUNKS_SCOPE,)})
# The prefix of a conversation's agent scope, whose partition one build of the namespace
# fills beside every other agent's (`classes.BaseSpec.agent_scoped`).
AGENT_SCOPE: Final = "agent:"
# The methods a derived shadow's scope serves: its scans, and clusters trained within
# its label sets, which a reader's label sets select. Its rows are read through a
# per-reader label predicate, which a graph cannot apply.
DERIVED_METHODS: Final[frozenset[Method]] = frozenset({"exact", "codes_first", "ivf"})
# The kinds a class holds one of, with no scope.
_CLASS_KINDS: Final = frozenset({"table", "copy", "upgrade", "discovery"})
# The slot kinds a scope of its own holds rows of.
_SCOPE_KINDS: Final[tuple[SlotKind, ...]] = ("method", "build")

Scan = Literal["exact", "codes_first"]
# Where a scope's configured method comes from: its class default, an admin's `method`
# row, or one the upgrade wrote for a namespace from before the staging build.
Source = Literal["default", "override", "upgrade"]
# A scope whose `hnsw` is the class default and whose graph no build is asked for: a
# document namespace below the graph minimum (`below_min_size`) or past it with its
# back-fill unsettled (`backfill_pending`) or its graph past the memory budget
# (`over_budget`), or any other scope (`default_not_built`), whose class default no build
# reads: a code store's whole namespace among them. A memory scope whose `ivf` is the
# class default reads `default_not_built` too while no scope's row asks for the
# namespace's copy (`_copy_asked`).
Reason = Literal[
    "method_not_served",
    "unknown_method",
    "not_built",
    "building",
    "moving",
    "failed",
    "state_unread",
    "copy_not_clustered",
    "below_min_size",
    "backfill_pending",
    "over_budget",
    "default_not_built",
]
# What answers a graph scope's search while its graph cannot: its coded copy, through
# its clusters once they are verified, or a full-precision scan.
Fallback = Literal["copy", "exact"]
FALLBACKS: Final[tuple[Fallback, ...]] = get_args(Fallback)
COPY_NOT_CLUSTERED: Final = "copy_not_clustered"
# The reasons of a scope whose `hnsw` is the class default and whose graph no build is
# asked for (`_unasked`), and of a memory scope whose `ivf` is, with no copy asked for.
UNASKED: Final[frozenset[Reason]] = frozenset(
    {"below_min_size", "backfill_pending", "over_budget", "default_not_built"}
)
# The phase and the reason of a graph whose `build` row is not `ready`, by the row's
# value as the cached state reads it (`domain.slot_value`, which reads a row the release
# before this one failed for the index cache as `held`); any other value, or no row, is
# a graph still to build.
_NOT_READY: Final[Mapping[str, tuple[MethodPhase, Reason]]] = MappingProxyType(
    {
        vi.BUILDING: ("building", "building"),
        vi.HELD: ("held", "not_built"),
        vi.FAILED: ("failed", "failed"),
    }
)
_QUEUED: Final[tuple[MethodPhase, Reason]] = ("queued", "not_built")
# The phase and the reason of a move whose check has not passed (`state.SlotValues.moves`),
# by its `build` row's value: the method it moves from serves meanwhile.
_MOVE_PHASES: Final[Mapping[str, tuple[MethodPhase, Reason]]] = MappingProxyType(
    {
        vi.QUEUED: ("queued", "moving"),
        vi.VERIFYING: ("verifying", "moving"),
        vi.FAILED: ("failed", "failed"),
    }
)
# The phase of an `ivf` scope by its `build` row's value; any other value, or no row,
# is a build still to begin.
_IVF_PHASES: Final[Mapping[str, MethodPhase]] = MappingProxyType(
    {
        vi.QUEUED: "queued",
        vi.CLUSTERING: "clustering",
        vi.VERIFYING: "verifying",
        vi.READY: "ready",
        vi.FAILED: "failed",
    }
)


def slot(kind: SlotKind, cls: VectorClass, scope: str = "") -> str:
    """The slot name of (kind, class, scope). The namespace-wide scope keeps the bare
    names (`method`, `build`, `reset`, ...), in the class's own state table; every other
    scope is `<kind>/<class>/<scope>`; `table`, `copy`, `upgrade` and `discovery` are
    `<kind>/<class>`. The graph slot is `domain.graph_slot`'s."""
    if kind in _CLASS_KINDS:
        return f"{kind}/{cls}"
    if not scope:
        return kind
    return vi.scope_prefix(kind, cls) + scope


# The namespace-wide rows of a document namespace's `ivf` method: the centroid
# generation its reads route by, its coded copy's fill and the band its copy rows take.
GENERATION_SLOT: Final = slot("generation", "documents")
COPY_SLOT: Final = slot("copy", "documents")
TABLE_SLOT: Final = slot("table", "documents")
# The target's row of its derived shadow's rows in the documents copy: `ready` once a
# fill copied every chunk of the shadow, with the start of each fill statement
# (`vi.FILL_STARTED_AT`), which an erasure waits out. Apart from the scope's own rows
# (`_SCOPE_KINDS`), which a build of the scope would write.
SHADOW_COPY_SLOT: Final = f"{COPY_SLOT}/{DERIVED_SCOPE}"
# The target's rows of its derived shadow's `ivf`: the scope's method, its build, and
# the centroid generation a search routes the shadow's label sets by
# (`server/knowledge/app/shadow_clusters.py`).
SHADOW_METHOD_SLOT: Final = slot("method", "documents", DERIVED_SCOPE)
SHADOW_BUILD_SLOT: Final = slot("build", "documents", DERIVED_SCOPE)
SHADOW_GENERATION_SLOT: Final = slot("generation", "documents", DERIVED_SCOPE)
# The clusters of the shadow's copy whose rows a delete outside its clusters lease took,
# as `RECENTRE_SLOT` records a namespace's (`vector_recentre`).
SHADOW_RECENTRE_SLOT: Final = slot("recentre", "documents", DERIVED_SCOPE)
# The target's rows of its derived shadow's memory `ivf`: the scope's method, its build,
# and the centroid generation the fact leg routes the shadow's label sets by
# (`server/memory/app/shadow_clusters.py`).
MEMORY_SHADOW_METHOD_SLOT: Final = slot("method", "memory", DERIVED_SCOPE)
MEMORY_SHADOW_BUILD_SLOT: Final = slot("build", "memory", DERIVED_SCOPE)
MEMORY_SHADOW_GENERATION_SLOT: Final = slot("generation", "memory", DERIVED_SCOPE)
# The upkeep of its clusters (counts and a split's plan), and the clusters whose rows a
# delete outside the clusters lease took (`vector_ivf_maintenance`, `vector_recentre`).
MAINTENANCE_SLOT: Final = slot("maintenance", "documents")
RECENTRE_SLOT: Final = slot("recentre", "documents")
# The build of the clusters of a namespace whose graph is asked for, whose `build` row is
# its graph build's (`vector_ivf_build`), and what the namespace reads while its graph
# cannot serve.
CLUSTERS_SLOT: Final = slot("clusters", "documents")
FALLBACK_SLOT: Final = slot("fallback", "documents")
# The namespace an org-level row is under: none.
ORG_WIDE: Final = ""
# The org's marker, an org-level row written once, that the upgrade has kept the document
# namespaces from before the staging build on their scan.
UPGRADE_SLOT: Final = slot("upgrade", "documents")
# The org's row of the build's discovery, written at most hourly: the namespaces it found
# past the graph minimum and did not queue, with their back-fill unsettled
# (`vi.WAITING`) or their graph past the memory budget (`vi.OVER_BUDGET`). The state
# reads take its name from `vi.DISCOVERY`, `slot("discovery", "documents")`.
DISCOVERY_SLOT: Final = vi.DISCOVERY
# The keys of the `generation` row's detail the namespace's next training reads: the
# first and last cluster id the copy's rows are filed under, and what capped their
# count. A user erasure that deletes the generation the row names keeps these alone.
FILED_IDS: Final = "ids"
CLUSTERS_CAPPED_BY: Final = "clusters_capped_by"
GENERATION_RETRAIN_KEYS: Final = (FILED_IDS, CLUSTERS_CAPPED_BY)


def scan_method(table: str, column: str = "embedding") -> Scan:
    """`codes_first` when the column carries a Quantized codec, from the last probe of
    the columns, or from `CODED_TABLES` before any probe; else `exact`."""
    coded = codes_state.is_coded(table, column)
    if coded is None:
        cols = CODED_TABLES.get(table.removeprefix("loom."))
        coded = cols is not None and column in cols[0]
    return "codes_first" if coded else "exact"


def class_scan(cls: VectorClass) -> Scan:
    """The scan method of the column the class's scans read (`scanned_columns`)."""
    return scan_method(*scanned_columns(cls)[0])


def shadow_scan(cls: VectorClass) -> Scan:
    """The scan of a derived shadow's rows. The documents' copy holds a shadow's chunks,
    sorted by their label set, so a search reads a filled shadow's copy codes first by
    the reader's label sets as key ranges: its scan is the class's (`class_scan`, the
    copy's). Any other class's is that of its first base table, which holds them. A
    memory search ranks a shadow's memories in the fact statement that ranks the
    namespace's, so memory's is `exact` where the memory default is `exact`, which takes
    that statement to full precision, and the base table's scan otherwise. The statement
    also reads at full precision while `vector_search_quantized_codes` is off or the table
    holds patch parts (`patch_parts.fact_codes_first`), which this does not read."""
    if cls in WHOLE_COPY_CLASSES:
        return class_scan(cls)
    if cls == "memory" and class_default(cls) == "exact":
        return "exact"
    return scan_method(CLASS_TABLES[cls][0].base)


def scope_scan(cls: VectorClass, scope: str = "") -> Scan:
    """The scan a scope of the class reads: a derived shadow's (`shadow_scan`) for the
    scope `derived`, the class's (`class_scan`) for every other."""
    return shadow_scan(cls) if scope == DERIVED_SCOPE else class_scan(cls)


def served_scan(cls: VectorClass, scope: str = "") -> Scan:
    """The scan that serves a scope of the class while no graph or clusters do: that of
    the scope's own base table (`_SCOPE_BASES`, the chunk table for memory's `chunks`,
    whose leg reads it), else the scope's (`scope_scan`)."""
    base = _SCOPE_BASES.get((cls, scope))
    return scope_scan(cls, scope) if base is None else scan_method(base)


def scope_default(cls: VectorClass, scope: str = "") -> Method:
    """The method a scope with no `method` row takes: for the scope `derived`, its scan,
    whatever the class default, which can be a graph no shadow takes; the class default
    (`class_default`) for every other."""
    return shadow_scan(cls) if scope == DERIVED_SCOPE else class_default(cls)


def state_address(namespace: str) -> tuple[str, str]:
    """The (namespace, scope) whose slots hold a namespace's method: a derived shadow's
    are its target's, under the scope `derived`, so no slot is written under a shadow's
    name; any other namespace's are its own, of the whole namespace."""
    if is_shadow(namespace):
        return target_of(namespace), DERIVED_SCOPE
    return namespace, ""


def class_default(cls: VectorClass) -> Method:
    """The class's default method, which `method_for` gives a scope with no `method` row.
    Read at call time: the seven settings are live."""
    match cls:
        case "documents":
            return settings.vector_method_default_documents
        case "memory":
            return settings.vector_method_default_memory
        case "code":
            return settings.vector_method_default_code
        case "conversations":
            return settings.vector_method_default_conversations
        case "entities":
            return settings.vector_method_default_entities
        case "tracker":
            return settings.vector_method_default_tracker
        case "other":
            return settings.vector_method_default_other
    raise ValueError(f"unknown vector class {cls!r}")


def fallback_of(cls: VectorClass, value: str) -> Fallback:
    """What a graph scope of `cls` reads while its graph cannot serve, by its `fallback`
    row's `value`: that choice, else the deployment's `vector_graph_fallback`. Only
    documents keep a coded copy every graph scope may read; every other class reads its
    exact path."""
    if cls != "documents":
        return "exact"
    chosen = value if value in FALLBACKS else settings.vector_graph_fallback
    return "exact" if chosen == "exact" else "copy"


def clustered_enough(values: state.SlotValues, ns: str, cls: VectorClass, scope: str = "") -> bool:
    """Whether a graph of (class, namespace, scope) may serve as far as its coded copy
    goes: always where the class's copy does not hold every namespace's rows
    (`WHOLE_COPY_CLASSES`), else while the copy's live rows, as its `copy` row last
    counted them, are below the class's scan threshold (`ivf.wants_clusters`), once its
    `generation` row names a generation, which the clusters' build writes only once
    their recall check passed, and until then while no clusters build was queued yet or
    its `clusters` row keeps the graph serving (`state.SlotValues.serving_graphs`): the
    first one was queued while the graph served, and the mark outlives every later reset
    and rebuild."""
    if cls not in WHOLE_COPY_CLASSES:
        return True
    # The count of whatever model the row names: it measures the namespace's size, which
    # a change of the embedding model leaves as it was until the copy is counted again.
    counted = values.vectors.get((ns, slot("copy", cls)))
    rows = counted.total if counted else 0
    if not ivf.wants_clusters(rows, scan_rows=thresholds.scan_rows(cls)):
        return True
    if generation_of(values.get((ns, slot("generation", cls, scope)), "")) > 0:
        return True
    # Holding a graph that served makes every search a whole-copy scan; serving it scans
    # the copy only for the reads it cannot serve, and each erasure restarts the clusters.
    clusters = (ns, slot("clusters", cls, scope))
    return clusters not in values or clusters in values.serving_graphs


def clusters_phase(value: str) -> MethodPhase:
    """The phase of a graph scope that waits for its copy's clusters (`clustered_enough`),
    by its `clusters` row's value: its clusters build's (`_IVF_PHASES`), but `queued` for
    a ready build, which serves no generation and so begins again once its copy holds
    rows."""
    phase = _IVF_PHASES.get(value, "queued")
    return "queued" if phase == "ready" else phase


def build_scope(cls: VectorClass, scope: str, method: str) -> str:
    """The scope whose `build` row says whether a scope's graph (`method` `hnsw`) or
    clusters (`ivf`) are ready, and whose `generation` row an `ivf` scope reads: the
    namespace-wide one for a conversation's agent scope, since one build of the
    namespace fills every agent's partition, and for a memory scope's clusters, since
    one `ivf` build of the namespace fills its coded copy with both scopes' rows; the
    scope's own for any other, a memory scope's graph included, which a build unit of
    its own fills (`IndexSpec.scopes`)."""
    if cls == "conversations" and scope.startswith(AGENT_SCOPE):
        return ""
    if cls == "memory" and scope in MEMORY_SCOPES and method == vi.IVF:
        return ""
    return scope


def _known(word: str) -> TypeGuard[Method]:
    return word in METHODS


@dataclass(frozen=True)
class MethodState:
    """A scope's method as a reader resolves it."""

    cls: VectorClass
    scope: str
    # The method chosen: the scope's override, or the class default.
    configured: Method
    # The method reads use now.
    serving: Method
    phase: MethodPhase
    source: Source
    # Why `serving` differs from what the stored row asked for; None when it does not.
    reason: Reason | None
    # The graph table a scope serving `hnsw` reads (`_graph_table`); None otherwise.
    table: str | None = None
    # The centroid generation an `ivf` scope reads, or a graph scope's `copy` fallback
    # reads through; 0 otherwise, and for a copy read as one cluster.
    generation: int = 0
    # The band base of the scope's coded copy rows; 0 for the shared buckets. The
    # cached state holds no slot's detail, so a reader takes an `ivf` scope's band with
    # its centroids (the `generation` row's detail), and this stays 0.
    band: int = 0
    # What serves a graph scope while its graph cannot (`fallback_of`).
    fallback: Fallback = "exact"

    def asks_graph(self) -> bool:
        """Whether the scope's graph is asked for (`vi.asks_graph`): its method is `hnsw`,
        by a `method` row, or by the class default once the build's discovery or a set of
        the class default asked for its build; a scope of the class default with no build
        asked for reads one of `UNASKED`. What such a scope reads while its graph cannot
        serve is its fallback (`fallback_of`)."""
        return self.configured == "hnsw" and self.reason not in UNASKED

    def graph_skip(self) -> str | None:
        """Why a search names the scan for a scope whose method is `hnsw` or `ivf` and
        whose graph or clusters do not serve: `below_min_size` for a document namespace
        that follows the class default below the graph minimum, `building` for a graph or
        clusters asked for; None for one past the minimum that the discovery did not
        queue, for any other scope whose class default no build reads, and for an `ivf`
        of the class default, since an `ivf` build begins only for a namespace whose
        `method` row names it."""
        if self.reason == "below_min_size":
            return vi.SKIP_BELOW_MIN
        if self.reason in UNASKED or (self.configured == "ivf" and self.source == "default"):
            return None
        return vi.SKIP_BUILDING


async def method_for(
    org: str, ns: str, cls: VectorClass, scope: str = "", *, spec: vi.IndexSpec
) -> MethodState:
    """The method of (class, namespace, scope) from the state rows of `spec`, the plane's
    spec whose state table holds the class's slots. An unreadable state serves the
    class's scan, which is always correct."""
    return method_from(await state.slot_values(spec, org), ns, cls, scope)


def _method_row(
    values: state.SlotValues, ns: str, cls: VectorClass, scope: str
) -> tuple[str, Source]:
    """The `method` row a scope follows and who wrote it: a scope with no row of its own
    takes the namespace-wide row, but a derived shadow's takes its scan, since the
    namespace's method can be a graph; a stored `vi.DEFAULT` is the scope's default, with
    no fallback to that row."""
    method_slot = (ns, slot("method", cls, scope))
    raw = values.get(method_slot, "")
    if scope and not raw and scope != DERIVED_SCOPE:
        method_slot = (ns, slot("method", cls))
        raw = values.get(method_slot, "")
    if not raw or raw == vi.DEFAULT:
        return "", "default"
    # An admin's choice, or the upgrade's.
    return raw, "upgrade" if method_slot in values.by_upgrade else "override"


def method_from(
    values: state.SlotValues | None, ns: str, cls: VectorClass, scope: str = ""
) -> MethodState:
    """`method_for` over an org's slot values as `state.slot_values` read them, for a
    caller that resolves many namespaces from one read; None, an unread state, serves
    the scope's scan. An access mirror reads no slot: it serves `codes_first`, its one
    method in this release, as its default, the compressed scan of the access lists that
    may admit the reader with the per-row access check, which reads the whole mirror by
    exact scan where those lists do not narrow the read. A derived shadow is read as its
    target's scope `derived` (`state_address`)."""
    if is_mirror_name(ns):
        fixed = served("codes_first", cls)
        return MethodState(
            cls,
            scope,
            configured=fixed,
            serving=fixed,
            phase="ready",
            source="default",
            reason=None,
        )
    if cls == "memory" and scope == CHUNKS_SCOPE:
        return _chunks(values, ns)
    if not scope:
        ns, scope = state_address(ns)
    scan = scope_scan(cls, scope)
    if values is None:
        return MethodState(
            cls,
            scope,
            configured=scan,
            serving=scan,
            phase="ready",
            source="default",
            reason="state_unread",
        )
    raw, source = _method_row(values, ns, cls, scope)
    method, reason = _configured(raw, cls, scope)
    serving: Method = method
    phase: MethodPhase = "ready"
    # The `build` row that says whether the scope's method is ready (`build_scope`): a
    # move is of the documents namespace-wide scope alone, whose own row it is.
    build_slot = (ns, slot("build", cls, build_scope(cls, scope, method)))
    build = values.get(build_slot, "")
    move = values.moves.get(build_slot) if moves_checked(cls, scope) else None
    if method not in SERVED[cls] or (scope == DERIVED_SCOPE and method not in DERIVED_METHODS):
        serving, reason = scan, "method_not_served"
    elif move is not None and move.target == method:
        # The method moved from serves until the build's check of the move passes, a
        # graph only while the row keeps it: a row the release before this one wrote
        # names `hnsw` with no graph.
        phase, reason = _MOVE_PHASES.get(build, _MOVE_PHASES[vi.QUEUED])
        kept = move.serving != vi.HNSW or build_slot in values.serving_graphs
        serving = served(move.serving, cls) if kept else scan
    elif method == "hnsw":
        if source == "default" and not _default_graph(values, ns, cls, scope):
            # No build of the class default's graph is asked for: a `build` row is another
            # method's, or one the build turns `off`.
            serving, (phase, reason) = scan, _unasked(cls, scope, ns, values)
        elif build != vi.READY:
            phase, reason = _NOT_READY.get(build, _QUEUED)
            if build_slot in values.serving_graphs:
                reason = None  # the graph the build replaces serves until its swap
            else:
                serving = scan
        if serving == "hnsw" and not clustered_enough(values, ns, cls, scope):
            # A graph past the scan threshold waits for its copy's clusters: the class's
            # scan serves meanwhile, as it does while the graph is built.
            phase = clusters_phase(values.get((ns, slot("clusters", cls, scope)), ""))
            serving, reason = scan, COPY_NOT_CLUSTERED
    elif method == "ivf" and source == "default" and cls != "memory":
        # Searches route by no cluster and no build reads the class default: the scan
        # serves (`serves_once_ready`), and a move away from it moves from that scan.
        serving = scan
        phase, reason = _QUEUED
    elif (
        method == "ivf" and source == "default" and cls == "memory" and not _copy_asked(values, ns)
    ):
        # No memory scope's row asks for the namespace's copy build: the writes stop
        # copying into the copy and its sweep deletes it, whatever its `build` row still
        # says. While one does, that build fills the copy with this scope's rows too.
        serving, phase, reason = scan, "queued", "default_not_built"
    elif method == "ivf":
        phase = _IVF_PHASES.get(build, "queued")
        if cls not in WHOLE_COPY_CLASSES and (
            build != vi.READY or build_slot not in values.clustered
        ):
            # The scope's copy holds its rows only once its build filled it; a `ready`
            # row of no `ivf` build is a graph's.
            serving = scan
            if phase == "ready":
                phase = "queued"
            reason = _ivf_unready(build)
    # The generation a graph scope's fallback reads through: none for a scope of the class
    # default whose graph is not asked for.
    graph = method == "hnsw" and reason not in UNASKED and cls in WHOLE_COPY_CLASSES
    generation = (
        generation_of(
            values.get((ns, slot("generation", cls, build_scope(cls, scope, method))), "")
        )
        if serving == "ivf" or graph
        else 0
    )
    return MethodState(
        cls,
        scope,
        configured=method,
        serving=serving,
        phase=phase,
        source=source,
        reason=reason,
        table=_graph_table(cls, scope, values.get((ns, vi.graph_slot(cls)), ""))
        if serving == "hnsw"
        else None,
        generation=generation,
        fallback=fallback_of(cls, values.get((ns, slot("fallback", cls, scope)), "")),
    )


def _chunks(values: state.SlotValues | None, ns: str) -> MethodState:
    """The memory scope `chunks`: configured with `chunks_method` of the two memory
    scopes, from the source of the one that names it (`private` on a tie), which reads
    `codes_first` as `exact` where the table has no codec. Its `hnsw` is the chunk
    graph's, built while either scope's own `method` row, or with none the namespace's,
    says `hnsw`, and its `ivf` the chunk copy's, built while neither says `hnsw` and one
    says `ivf` (`IndexSpec.follows`, `domain.follows_method`). The graph serves once its
    own `build` row says `ready`, or while that build keeps the graph it replaces
    serving; the clusters once that row is the `ivf` build's own and `ready` under the
    reset the chunk index reads (`state.SlotValues.clustered`), at the generation its
    own `generation` row names; the scan of its table until then. A scope whose `hnsw`
    or `ivf` is the class default builds nothing: while the other scope's asks for a
    build it ranks as its scan, so the chunks scope serves what the chunk build builds,
    and while neither asks for one the chunks scope reads as theirs: `default_not_built`,
    for a default `hnsw` and a default `ivf` alike. Any other method is served as that
    scan, which the chunk leg reads whatever the method: `method_not_served` names a
    configured method it does not read. An unread state
    serves the scan. `values` are the chunk index's state's, which reads its own `build`
    row's graph (`state.SlotValues.serving_graphs`)."""
    scopes = [method_from(values, ns, "memory", s) for s in MEMORY_SCOPES]
    private, shared = scopes
    # The chunk build follows the scopes' rows alone (`domain.follows_method`): while one
    # asks for a build, a scope whose `hnsw` or `ivf` asks for none ranks as its scan.
    asking = any(m.configured in ("hnsw", "ivf") and _asked(m) for m in scopes)
    ranked = [class_scan("memory") if asking and not _asked(m) else m.configured for m in scopes]
    configured = chunks_method(*ranked)
    picked = private if ranked[0] == configured else shared
    serving: Method = served_scan("memory", CHUNKS_SCOPE)
    if configured == "codes_first" and serving == "exact":
        configured = "exact"
    phase: MethodPhase = "ready"
    reason: Reason | None = "method_not_served" if serving != configured else None
    build_slot = (ns, slot("build", "memory", CHUNKS_SCOPE))
    build = "" if values is None else values.get(build_slot, "")
    generation = 0
    if values is None:
        reason = "state_unread"
    elif configured in ("hnsw", "ivf") and not asking:
        # No scope's `hnsw` or `ivf` asks for a build: nor does the chunk build, which
        # follows their rows.
        phase, reason = picked.phase, picked.reason
    elif configured == "hnsw":
        reason = None
        if build != vi.READY:
            phase, reason = _NOT_READY.get(build, _QUEUED)
        if build == vi.READY or build_slot in values.serving_graphs:
            serving, reason = "hnsw", None
    elif configured == "ivf":
        phase = _IVF_PHASES.get(build, "queued")
        if build == vi.READY and build_slot in values.clustered:
            serving, reason = "ivf", None
            generation = generation_of(
                values.get((ns, slot("generation", "memory", CHUNKS_SCOPE)), "")
            )
        else:
            phase = "queued" if phase == "ready" else phase
            reason = _ivf_unready(build)
    return MethodState(
        "memory",
        CHUNKS_SCOPE,
        configured=configured,
        serving=serving,
        phase=phase,
        source=picked.source,
        reason=reason,
        # The chunk index has one graph table (`IndexSpec.tables`): no slot names another.
        table=_graph_table("memory", CHUNKS_SCOPE, "") if serving == "hnsw" else None,
        generation=generation,
    )


def _asked(state: MethodState) -> bool:
    """Whether a memory scope's `hnsw` or `ivf` asks for a build: an `hnsw` whose graph
    no build reads (`UNASKED`) and an `ivf` of the class default ask for none. Such an
    `ivf` still serves the namespace's copy while the other scope's row asks for its
    build (`_copy_asked`)."""
    if state.configured == "ivf":
        return state.source != "default"
    return state.reason not in UNASKED


def _copy_asked(values: Mapping[tuple[str, str], str], ns: str) -> bool:
    """Whether the namespace's one memory `ivf` build, which fills its coded copy with
    both scopes' rows (`build_scope`), is asked for: a memory scope's own `method` row,
    or with none the namespace-wide one, says `ivf`, as `domain.asks_clusters` reads the
    memory index's rows. While it is, the writes copy into the copy and the build keeps
    it (`copy_writes.ivf_bands`); a scope whose `ivf` is the class default reads that
    copy then, and the scan otherwise."""
    bare = values.get((ns, slot("method", "memory")), "")
    return any(
        (values.get((ns, slot("method", "memory", scope)), "") or bare) == vi.IVF
        for scope in MEMORY_SCOPES
    )


def _ivf_unready(build: str) -> Reason:
    """Why the scan serves a scope whose clusters are not ready, from the `build` row
    that says whether they are: their build failed, is under way, or has not begun."""
    if build == vi.FAILED:
        return "failed"
    return "building" if build in (vi.CLUSTERING, vi.VERIFYING) else "not_built"


def _graph_table(cls: VectorClass, scope: str, placed: str) -> str:
    """The graph table a scope serving `hnsw` reads: of the graph tables of the scope's
    base table (`_SCOPE_BASES`, else the class's first), the one the namespace's graph
    slot names (`placed`, '' with no row), else the first, where an index with no slot
    row is."""
    tables = CLASS_TABLES[cls]
    base = _SCOPE_BASES.get((cls, scope), tables[0].base)
    graph = next(t.graph for t in tables if t.base == base)
    return placed if placed in graph else graph[0]


def configured(raw: str, cls: VectorClass, scope: str = "") -> Method:
    """The method a stored `method` value, `raw`, configures for a scope of the class,
    as `method_from` reads it: the scope's default (`scope_default`) for none or
    `default`, its scan (`scope_scan`) for `brute_force` or a word this release does not
    know, and `exact` for `codes_first` where that scan is `exact`."""
    return _configured("" if raw == vi.DEFAULT else raw, cls, scope)[0]


def _configured(raw: str, cls: VectorClass, scope: str = "") -> tuple[Method, Reason | None]:
    """`configured` of a value that is not `default`, and why it is not the stored one:
    `unknown_method` for a word this release does not know."""
    scan = scope_scan(cls, scope)
    stored = raw or scope_default(cls, scope)
    method: Method
    reason: Reason | None = None
    if stored == vi.BRUTE_FORCE:
        method = scan
    elif _known(stored):
        method = stored
    else:
        method, reason = scan, "unknown_method"
    if method == "codes_first" and scan == "exact":
        method = "exact"
    return method, reason


def moves_checked(cls: VectorClass, scope: str) -> bool:
    """Whether the index build checks a move of (class, scope) to a scan or to clusters
    before searches take it: the documents namespace-wide scope's, whose `build` row
    the document index build reads. A move of any other scope serves at once."""
    return cls == "documents" and not scope


def served(word: str, cls: VectorClass) -> Method:
    """The method a stored word serves for the class: the method it configures
    (`_configured`), or the class's scan for one this build does not serve."""
    method = _configured(word, cls)[0]
    return method if method in SERVED[cls] else class_scan(cls)


def serves_once_ready(method: str, value: str, cls: VectorClass) -> str:
    """What `method` serves once ready under a `method` row that holds `value`, as
    `method_from` reads it: the class's scan for an `ivf` that is the class default (no
    row, or the word `default`), whose searches route by no cluster; else `method`. A
    memory scope that follows such an `ivf` reads the namespace's copy while the other
    scope's row asks for that copy's build (`_copy_asked`), and its scan otherwise, but
    no move of a memory scope is checked (`moves_checked`), so what it serves decides no
    move."""
    return class_scan(cls) if method == vi.IVF and value in ("", vi.DEFAULT) else method


def _default_graph(values: state.SlotValues, ns: str, cls: VectorClass, scope: str) -> bool:
    """Whether a scope whose `hnsw` is the class default reads a graph whose build is
    asked for: the documents whole-namespace scope's own (`builds_default`) once the
    discovery or a set of the class default asked for it, or the namespace's graph that
    fills the scope's partition (`_namespace_graph`)."""
    if builds_default(cls, scope, vi.HNSW):
        return ns in values.graphs
    return _namespace_graph(values, ns, cls, scope)


def _namespace_graph(values: state.SlotValues, ns: str, cls: VectorClass, scope: str) -> bool:
    """Whether a scope whose partition one build of the namespace fills (`build_scope`)
    has that build asked for: the namespace-wide `method` row says `hnsw`."""
    return (
        bool(scope)
        and not build_scope(cls, scope, vi.HNSW)
        and values.get((ns, slot("method", cls)), "") == vi.HNSW
    )


def _unasked(
    cls: VectorClass, scope: str, ns: str, values: state.SlotValues
) -> tuple[MethodPhase, Reason]:
    """The phase and reason of a scope whose `hnsw` is the class default and whose graph
    no build is asked for: a document namespace waits for the graph minimum, or with the
    discovery's row listing it past the minimum for its back-fill or for room in the
    memory budget; any other scope has no build that the default begins
    (`builds_default`), and neither has a code store, which the build's discovery leaves
    out whatever its size. A mirror never reaches here, its method being fixed, nor a
    derived shadow, whose scope's default is a scan (`method_from`)."""
    if not builds_default(cls, scope, vi.HNSW) or is_reserved_name(ns):
        return "queued", "default_not_built"
    if ns in values.waiting:
        return "queued", "backfill_pending"
    if ns in values.over_budget:
        return "queued", "over_budget"
    return "below_minimum", "below_min_size"


def builds_default(cls: VectorClass, scope: str, method: Method) -> bool:
    """Whether a scope whose class default is `method` has that default's graph built: the
    documents class's whole-namespace scope with `hnsw`, which the build's discovery
    queues past the graph minimum and a set of the class default over another method
    queues at once. No other scope's class default is built."""
    return cls == "documents" and not scope and method == vi.HNSW


def generation_value(generation: int, token: str) -> str:
    """The value of a `generation` row that names `generation`: its number, `:`, and a
    token of the serve that wrote it. An erased namespace numbers its generations from 1
    again, and the token keeps a reader that loaded the generation before the erasure
    from taking it for the new one."""
    return f"{generation}:{token}"


def generation_of(value: str) -> int:
    """The centroid generation a `generation` row's value names (`generation_value`); 0
    (the copy read as one cluster) for none or a value that is not one."""
    number = value.partition(":")[0]
    return int(number) if number.isdigit() else 0


def _present_sql(tables: Iterable[tuple[VectorClass, str, bool]]) -> str:
    """One existence read of (class, table, shadow) triples: a row per table with a row in
    the namespace, or with `shadow` in its derived shadow (`{shadow:String}`), tagged with
    the class and `shadow`, each table read on its `(org, namespace)` key prefix with
    `LIMIT 1`. Table names come from `CLASS_TABLES`, never from a request."""
    branches = []
    for cls, table, shadow in tables:
        param = "{shadow:String}" if shadow else "{ns:String}"
        branches.append(
            f"SELECT '{cls}' AS c, {int(shadow)} AS shadow FROM (SELECT 1 FROM {table} "
            f"WHERE org = {{org:String}} AND namespace = {param} LIMIT 1)"
        )
    return " UNION ALL ".join(branches)


_SHADOWED: Final = tuple((cls, table, True) for cls, table in SHADOWED_TABLES)
# Every class's base tables in the namespace and, in its derived shadow, the base tables a
# shadow's rows are written to; for a status of one class, the shadow's tables of it alone.
PRESENT: Final = _present_sql(
    [*((cls, t.base, False) for cls in VECTOR_CLASSES for t in CLASS_TABLES[cls]), *_SHADOWED]
)
SHADOW_PRESENT: Final[Mapping[VectorClass, str]] = MappingProxyType(
    {cls: _present_sql(t for t in _SHADOWED if t[0] == cls) for cls in SHADOWED_CLASSES}
)


@dataclass(frozen=True)
class Present:
    """The classes a namespace holds rows of (`own`), and those its derived shadow holds
    rows of (`shadowed`), each the scope `derived` of the namespace."""

    own: frozenset[VectorClass]
    shadowed: frozenset[VectorClass]


async def classes_present(org: str, ns: str, *, ch: _CHClient | None = None) -> Present:
    """The classes the namespace and its derived shadow hold rows of, from one statement.
    Raises when unread."""
    params = {"org": org, "ns": ns, "shadow": shadow_of(ns)}
    rows = await (ch or _default_client()).query_all(PRESENT, params=params)
    return Present(_classes(rows, shadow=False), _classes(rows, shadow=True))


async def shadow_classes(
    org: str, ns: str, cls: VectorClass, *, ch: _CHClient | None = None
) -> frozenset[VectorClass]:
    """`Present.shadowed` of `cls`, one of `SHADOWED_CLASSES`, read from the shadow's
    tables of that class alone. Raises when unread."""
    params = {"org": org, "shadow": shadow_of(ns)}
    rows = await (ch or _default_client()).query_all(SHADOW_PRESENT[cls], params=params)
    return _classes(rows, shadow=True)


def _classes(rows: list[dict[str, Any]], *, shadow: bool) -> frozenset[VectorClass]:
    held = {r["c"] for r in rows if bool(r["shadow"]) == shadow}
    return frozenset(c for c in VECTOR_CLASSES if c in held)


async def scopes_of(
    org: str, ns: str, classes: Collection[VectorClass], *, spec: vi.IndexSpec
) -> dict[VectorClass, set[str]]:
    """The scopes of each of `classes`, whose slots the state of `spec` holds, that hold
    a `method` or `build` row in `ns`, from one walk of the namespace's slots in the
    read `method_for` keeps; none when the state cannot be read. The namespace-wide
    scope's slot is `slot(kind, cls)`; another scope's is `<kind>/<class>/` followed by
    the scope. A kind and a class hold no `/`, so that prefix ends at the name's second
    `/`, and the scope, which may hold one, is the rest."""
    found: dict[VectorClass, set[str]] = {cls: set() for cls in classes}
    whole = {slot(kind, cls): cls for cls in classes for kind in _SCOPE_KINDS}
    prefixes = {vi.scope_prefix(kind, cls): cls for cls in classes for kind in _SCOPE_KINDS}
    for name, value in ((await state.namespace_slots(spec, org, ns)) or {}).items():
        if not value:
            continue
        if (cls := whole.get(name)) is not None:
            found[cls].add("")
            continue
        cut = name.find("/", name.find("/") + 1) + 1  # 0 for a name with no second `/`
        if cut and cut < len(name) and (cls := prefixes.get(name[:cut])) is not None:
            found[cls].add(name[cut:])
    return found


@dataclass(frozen=True)
class Switch:
    """What setting (class, namespace, scope) to a method writes, from the state read
    when it was planned."""

    cls: VectorClass
    scope: str
    # The method set, served as `exact` where the class's scan is.
    method: Method
    # The scope's method before the change.
    current: MethodState
    # What the `method` row holds before the change, and after it: the method, or the
    # word `default` for a cleared override.
    stored: str
    value: str
    # What the scope's build reads as its method before the change: its `method` row,
    # or for a build unit with none of its own (`IndexSpec.scopes`) the namespace-wide
    # row, which its build reads in its place.
    built: str
    # What a move away from the graph that serves keeps of it in the queued row, so the
    # graph serves until the move's check passes (`domain.kept_graph`); none otherwise.
    kept: Mapping[str, Any] = field(default_factory=dict)
    # The scopes whose graph follows the class's scopes (`IndexSpec.follows`) and is
    # built again by the set's reset too (`_followers_rebuilt`); none for a set that
    # writes no reset.
    followers: tuple[str, ...] = ()
    # Whether a cleared override of a class default `hnsw` leaves the scope on the graph
    # the namespace-wide `hnsw` row asks for, whose one build fills its partition
    # (`_namespace_graph`).
    namespace_graph: bool = False
    # Whether a set of `ivf` on a scope of a class whose scopes build apart finds the
    # namespace's one `ivf` build, which fills its copy with every scope's rows, asked for
    # by another scope and not failed (`_namespace_copy`).
    namespace_copy: bool = False

    @property
    def builds(self) -> bool:
        """Whether a build is queued: the method changes, a failed build of it is begun
        again, or the row the scope's build reads newly names a graph or clusters
        (`built`); for a cleared override, never where it leaves the scope on its class's
        scan (`unbuilt_default`) or on the graph the namespace's build already fills
        (`namespace_graph`); for `ivf`, never where the namespace's `ivf` build already
        fills the copy with the scope's rows (`namespace_copy`), whose clusters keep
        serving the other scope. A build reads the row as written, so the queued row is what
        keeps it from stamping a `ready` row an earlier build left, which vouches for none
        of the rows written meanwhile. A scope whose build already read `hnsw` through the
        namespace-wide row writes its own row alone: its graph vouches for those rows. An
        `hnsw` row over the class default's graph, its build asked for, queues none: the
        build reads the namespace as asking for that graph either way (`vi.asks_graph`),
        and goes on. A derived shadow's scope queues a build for `ivf` alone, its
        clusters' (`shadow_clusters`): its scans serve at once."""
        if self.unbuilt_default or self.namespace_graph or self.namespace_copy:
            return False
        if self.scope == DERIVED_SCOPE and self.value != vi.IVF:
            return False
        newly = (
            self.value in (vi.HNSW, vi.IVF)
            and self.value != self.built
            and not (self.value == vi.HNSW and self._default_graph_asked)
        )
        return self.method != self.current.configured or self.current.phase == "failed" or newly

    @property
    def unbuilt_default(self) -> bool:
        """Whether a cleared override leaves the scope on its class's scan with no build:
        its class default is a graph no build reads for the scope (`builds_default`) and
        no build of the namespace fills (`namespace_graph`), or the documents default's
        graph, which the scope already follows with none asked for (`UNASKED`): the
        build's discovery asks for it past the graph minimum, below which a scan is as
        fast, of any namespace but a mirror, a code store or a derived shadow. A clear to
        a default of another method queues its build as a set of that method does."""
        return (
            self.value == vi.DEFAULT
            and self.method == vi.HNSW
            and not self.namespace_graph
            and (
                not builds_default(self.cls, self.scope, self.method)
                or self.current.reason in UNASKED
            )
        )

    @property
    def asks_default_graph(self) -> bool:
        """Whether a cleared override leaves the class default's graph asked for: on the
        documents class's whole-namespace scope whose class default is `hnsw`
        (`builds_default`), it queues that graph (`asks_index`) or keeps the graph an
        `hnsw` override asked for, whose build row names `hnsw` (`vi.asks_graph`); never
        where it leaves the scope on its scan (`unbuilt_default`)."""
        return (
            self.value == vi.DEFAULT
            and builds_default(self.cls, self.scope, self.method)
            and not self.unbuilt_default
        )

    @property
    def default_graph_gated(self) -> bool:
        """Whether the change waits for every live process to run
        `vi.DEFAULT_GRAPH_MIGRATION`, below which a process reads a graph asked for with
        no `hnsw` method row as none and copies no index row into it: the change leaves
        such a graph asked for (`asks_default_graph`), or sets another method over one
        (`_default_graph_asked`). From that `method` row on, a search and the build wait
        out only the beat below the index's migration for the graph, or for the one a
        move keeps serving (`vi.IndexState.below_ms`), which would then miss the chunks
        such a process wrote."""
        return self.asks_default_graph or self._default_graph_asked

    @property
    def _default_graph_asked(self) -> bool:
        """Whether the scope follows its class default, `hnsw`, a graph whose build is
        asked for (`method_from`)."""
        current = self.current
        return (
            current.source == "default"
            and current.configured == vi.HNSW
            and builds_default(self.cls, self.scope, vi.HNSW)
            and current.reason not in UNASKED
        )

    @property
    def asks_index(self) -> bool:
        """Whether the change queues the build of a graph or clusters: a build is queued
        (`builds`) for a row that names `hnsw` or `ivf`, or for a cleared override of a
        class default `hnsw` that the build builds (`unbuilt_default`). A cleared
        override of any other default queues no graph or clusters: no build reads the
        word `default` as clusters."""
        if not self.builds:
            return False
        if self.value == vi.DEFAULT:
            return self.method == vi.HNSW
        return self.value in (vi.HNSW, vi.IVF)

    @property
    def writes_method(self) -> bool:
        """Whether the `method` row is written: the value it stores changes, or an admin
        sets the method the upgrade's row holds, which makes the choice theirs."""
        return self.value != self.stored or self.current.source == "upgrade"

    @property
    def serves(self) -> str:
        """What the method set serves once ready (`serves_once_ready`)."""
        return serves_once_ready(self.method, self.value, self.cls)

    @property
    def moves(self) -> bool:
        """Whether the queued build is a move to a scan or to clusters whose check the
        index build runs before searches take it, the method serving now serving until
        then (`domain.move_of`): what serves once it is ready (`serves`) is not what
        serves now, and what serves now is not the method set itself, which
        `domain.move_of` reads as no move. Clearing an override that serves the scan
        while the class default is `ivf` moves nothing: that default serves the same
        scan; nor does clearing a failed `ivf` override that its clusters serve."""
        return (
            self.builds
            and self.method in vi.MOVE_TARGETS
            and self.current.serving != self.serves
            and self.current.serving != self.method
            and moves_checked(self.cls, self.scope)
        )

    @property
    def changed(self) -> bool:
        return self.builds or self.writes_method


async def plan(
    org: str,
    ns: str,
    cls: VectorClass,
    scope: str,
    method: Method,
    *,
    clear: bool,
    spec: vi.IndexSpec,
    values: state.SlotValues | None = None,
) -> Switch:
    """What setting (class, namespace, scope) to `method` writes, or with `clear`
    clearing its override: the `method` row then holds the word `default`, which
    `method_for` reads as the class default (`method`), a later change of it included.
    The state, `values` where the caller read it, is read now, with sequential
    consistency, so a row another replica wrote a moment ago, a set's own included, is in
    it; one that cannot be read raises the store's error (`state.fresh_slot_values`). A
    move away from the graph that serves reads the graph's `build` row now too, for what
    it keeps of it."""
    if values is None:
        values = await state.fresh_slot_values(spec, org)
    current = method_from(values, ns, cls, scope)
    effective: Method = (
        "exact" if method == "codes_first" and scope_scan(cls, scope) == "exact" else method
    )
    stored = values.get((ns, slot("method", cls, scope)), "")
    built = stored
    if not stored and spec.builds_scope(cls, scope):
        built = values.get((ns, slot("method", cls)), "")
    value = vi.DEFAULT if clear else method
    shared = clear and effective == vi.HNSW and _namespace_graph(values, ns, cls, scope)
    copy = not clear and effective == vi.IVF and _namespace_copy(values, ns, cls, scope, spec)
    change = Switch(
        cls,
        scope,
        effective,
        current,
        stored,
        value,
        built,
        namespace_graph=shared,
        namespace_copy=copy,
    )
    if change.builds and value == vi.HNSW and spec.builds_scope(cls, scope):
        change = replace(change, followers=_followers_rebuilt(values, ns, cls, spec))
    if not (change.moves and current.serving == vi.HNSW):
        return change
    held = await state.fresh_build_state(spec, org, ns)
    return replace(change, kept=vi.kept_graph(held))


async def copy_filled_scopes(
    org: str, ns: str, cls: VectorClass, *, spec: vi.IndexSpec
) -> frozenset[str]:
    """The scopes of `cls` on which a set of `ivf` queues no build
    (`Switch.namespace_copy`): the namespace's one `ivf` build, asked for by another scope
    and not failed, already fills its copy with their rows. None of a class whose scopes
    do not build apart (`IndexSpec.scopes`), which reads no state, nor while the state
    cannot be read."""
    if spec.scope_class != cls or not spec.scopes:
        return frozenset()
    values = await state.slot_values(spec, org)
    if values is None:
        return frozenset()
    return frozenset(s for s in spec.scopes if _namespace_copy(values, ns, cls, s, spec))


def _namespace_copy(
    values: Mapping[tuple[str, str], str], ns: str, cls: VectorClass, scope: str, spec: vi.IndexSpec
) -> bool:
    """Whether the namespace's one `ivf` build of a class whose scopes build apart
    (`IndexSpec.scopes`), which fills its copy with every scope's rows (`build_scope`),
    is asked for by another scope, whose own `method` row, or with none the
    namespace-wide one, says `ivf`, and its `build` row says no failure."""
    if not spec.builds_scope(cls, scope):
        return False
    bare = values.get((ns, slot("method", cls)), "")
    others = (values.get((ns, slot("method", cls, s)), "") or bare for s in spec.scopes)
    built = values.get((ns, slot("build", cls, build_scope(cls, scope, vi.IVF))), "")
    return built != vi.FAILED and any(
        method == vi.IVF for s, method in zip(spec.scopes, others, strict=True) if s != scope
    )


def _followers_rebuilt(
    values: Mapping[tuple[str, str], str], ns: str, cls: VectorClass, spec: vi.IndexSpec
) -> tuple[str, ...]:
    """The scopes whose index follows the class's scopes (`_FOLLOWERS`) that a set of
    `hnsw` on one scope builds again: each one's method, `hnsw` while a followed scope's
    is (`domain.follows_method`), turns to `hnsw` from another, so its graph holds none of
    the rows written meanwhile; or its build failed, which only a reset begins again. A
    graph that serves before the set and after it holds every row and keeps serving."""
    bare = values.get((ns, slot("method", cls)), "")
    before = vi.follows_method(
        [values.get((ns, slot("method", cls, s)), "") or bare for s in spec.scopes]
    )
    return tuple(
        scope
        for scope in _FOLLOWERS.get(cls, ())
        if before != vi.HNSW or values.get((ns, slot("build", cls, scope)), "") == vi.FAILED
    )


async def switch(org: str, ns: str, change: Switch, *, spec: vi.IndexSpec, actor: str) -> bool:
    """Write `change`: first a `queued` build row naming the method and the one reads
    use until it is built, when a build is queued (`Switch.builds`); then the `method`
    row, when the value it stores changes or an admin adopts the upgrade's
    (`Switch.writes_method`). The build row goes first, so no pass finds the new method
    without a build that keeps the old one serving. A move to a scan or to clusters
    (`Switch.moves`) is checked by the index build before searches take it: its row says
    when it began and keeps the graph it moves from serving (`Switch.kept`). A queued
    graph of the namespace-wide scope, which the index build reads, writes a reset before
    both: a pass that read the graph `ready` before the change may still stamp it `ready`
    over the queued row, and that row then names an older reset, which vouches for
    nothing. A scope that is a build unit of its own (`IndexSpec.scopes`: a memory
    scope) writes its own reset, for the same reason, and the reset of each graph that
    follows the scopes which the set builds again (`Switch.followers`). For a cleared
    override (`Switch.asks_index`) the reset and the queued row are what ask for the
    class default's graph (`vi.asks_graph`). Whether a row was written. Its caller waits
    for `METHOD_SLOTS_MIGRATION` first."""
    try:
        await _write(org, ns, change, spec=spec, actor=actor)
    finally:
        # Each row is live once written: a write that raised after another leaves the
        # cached state as stale as one that succeeded.
        state.forget(spec, org)
    return change.changed


async def _write(org: str, ns: str, change: Switch, *, spec: vi.IndexSpec, actor: str) -> None:
    cls, scope = change.cls, change.scope
    method_slot = slot("method", cls, scope)
    # A memory scope's `ivf` queues the namespace's one copy build, whose row is the
    # namespace-wide one (`build_scope`); any other set queues the scope's own row, a
    # clear to a class default `ivf` included: no build reads `default` as `ivf`, so the
    # pass turns that row off and the other scope's copy build goes on.
    copy = spec.builds_scope(cls, scope) and change.value == vi.IVF
    build_slot = slot("build", cls, "" if copy else scope)
    if change.builds:
        body: Mapping[str, Any] = {"method": change.method, "serving": change.current.serving}
        stamp: tuple[str, ...] = (vi.QUEUED_AT,)
        if change.moves:
            body, stamp = vi.move_row(change.method, change.current.serving, change.kept)
        elif change.serves != change.method:
            # A cleared override's `ivf` moves nothing (`serves`): the row names `ivf`
            # serving, which `domain.move_of` reads as no move.
            body = {"method": change.method, "serving": change.method}
        detail = json.dumps(body)
        # A fill statement may still commit: the drop that begins the build waits it out.
        keep = (vi.FILL_STARTED_AT,)
        if build_slot == vi.BUILD:
            if change.method == vi.HNSW and change.asks_index:
                await state.request_reset(spec, org, [ns], vi.RESET_SET, actor=actor)
            await state.write_build(
                spec, org, ns, vi.QUEUED, detail=detail, keep=keep, stamp=stamp, actor=actor
            )
        else:
            if change.method == vi.HNSW and change.asks_index and spec.builds_scope(cls, scope):
                await state.write_scope_reset(
                    spec, org, ns, scope, vi.RESET_SET, followers=change.followers, actor=actor
                )
            await state.write_slot(
                spec,
                org,
                ns,
                build_slot,
                vi.QUEUED,
                detail=detail,
                keep=keep,
                stamp=stamp,
                actor=actor,
            )
    if change.writes_method:
        if method_slot == vi.METHOD:
            await state.write_method(spec, org, ns, change.value, actor=actor)
        else:
            await state.write_slot(
                spec, org, ns, method_slot, change.value, detail="{}", actor=actor
            )


async def set_fallback(
    org: str,
    ns: str,
    cls: VectorClass,
    scope: str,
    fallback: Fallback,
    *,
    spec: vi.IndexSpec,
    actor: str,
    values: state.SlotValues | None = None,
) -> bool:
    """Write the scope's `fallback` row, `fallback`, unless it holds that word already,
    by the state the caller read (`values`), else read now with sequential consistency
    (`state.fresh_slot_values`); whether it was written. No `method` or `build` row is
    written, so a failed build is not queued again. Its caller waits for
    `METHOD_SLOTS_MIGRATION` first: a server that predates the slot reads none and ranks a
    cold graph by its scan."""
    name = slot("fallback", cls, scope)
    if values is None:
        values = await state.fresh_slot_values(spec, org)
    if values.get((ns, name), "") == fallback:
        return False
    try:
        await state.write_slot(spec, org, ns, name, fallback, detail="{}", actor=actor)
    finally:
        state.forget(spec, org)
    return True
