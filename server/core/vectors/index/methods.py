"""The vector search method of a (vector class, namespace, scope), as a reader resolves
it from the state rows.

A method is `exact` (a full-precision scan), `codes_first` (a scan of the Quantized
codes, rescored at full precision), `hnsw` (a graph index) or `ivf` (clustered codes).
A scope with no `method` row takes its class's default, a platform setting; a scope
with a row takes the row's method. Each class's state table holds no other class's
slots (`classes.CLASS_TABLES`), so the namespace-wide scope of every class keeps the
bare slot names the build reads and writes (`method`, `build`, ...); every other scope
is `<kind>/<class>/<scope>`, and the per-class kinds are `<kind>/<class>`. A scope can
hold `/` (a branch name), so a slot name is looked up whole and never parsed.

`method_for` reads every value a newer build may store and serves what this build can:

- a method this build does not serve for the class (`SERVED`), `ivf` among them, reads
  as the class's scan method and names `method_not_served`; any other string reads as
  the scan and names `unknown_method`;
- a stored `brute_force`, the word `knowledge.vector_search_set` writes for a scan,
  reads as the class's scan method;
- a stored `default` is a cleared override: the class default, with no fallback to the
  namespace-wide row;
- `codes_first` on a table without a Quantized codec reads as `exact`;
- `hnsw` serves once its `build` row says `ready`, and the scan serves until then,
  unless the build keeps the graph it replaces serving until it moves its own parts
  in (`state.SlotValues.serving_graphs`). The memory scopes `private` and `shared` are
  partitions of one graph table that one build of the namespace fills, so both read
  the namespace-wide `build` row; so do a conversation's agent scopes
  (`agent:<agent>`), whose partitions one build of the namespace fills too.

So a replica of this build returns correct results while a newer one moves a scope to a
method this build does not know. A writer of a slot this module names, or of a method
other than `hnsw` and `brute_force`, waits for `machines.fleet_at(ch,
METHOD_SLOTS_MIGRATION)`, so no replica that predates these readers serves beside it.

Memory's write-time conflict check reads `method_for` to pick its candidate read, and
memory search's vector leg (`memory_vector_leg.plan_leg`) to pick its read of a scope.
The document read plan (`vector_index_read.plan`) reads the org's slots once and ranks
each namespace of a search by `method_from` over them. A build begins only for a
namespace whose `method` row says `hnsw` (`state.indexed_namespaces`), so both rank a
scope whose `hnsw` is the class default by its scan.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal, TypeGuard, get_args

from server.core.schema.vector_codec_ddl import CODED_TABLES
from server.core.vectors import codes_state
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state
from server.core.vectors.index.classes import (
    CLASS_TABLES,
    VECTOR_CLASSES,
    Method,
    VectorClass,
    columns_of,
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
    "copy",
    "fallback",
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
    {c: frozenset({"exact", "codes_first", "hnsw"}) for c in VECTOR_CLASSES}
)
# The memory scopes whose rows one graph table holds, a partition each: one build of the
# namespace fills both, under the namespace-wide `build` row.
_MEMORY_GRAPH_SCOPES: Final = frozenset({"private", "shared"})
# The prefix of a conversation's agent scope, whose partition one build of the namespace
# fills beside every other agent's (`classes.BaseSpec.agent_scoped`).
AGENT_SCOPE: Final = "agent:"
# The kinds a class holds one of, with no scope.
_CLASS_KINDS: Final = frozenset({"table", "copy"})
# The stored method word of a cleared override.
_CLEARED: Final = "default"

Scan = Literal["exact", "codes_first"]
Reason = Literal[
    "method_not_served", "unknown_method", "not_built", "building", "failed", "state_unread"
]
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


def slot(kind: SlotKind, cls: VectorClass, scope: str = "") -> str:
    """The slot name of (kind, class, scope). The namespace-wide scope keeps the bare
    names (`method`, `build`, `reset`, ...), in the class's own state table; every other
    scope is `<kind>/<class>/<scope>`; `table` and `copy` are `<kind>/<class>`."""
    if kind in _CLASS_KINDS:
        return f"{kind}/{cls}"
    if not scope:
        return kind
    return f"{kind}/{cls}/{scope}"


def scan_method(table: str, column: str = "embedding") -> Scan:
    """`codes_first` when the column carries a Quantized codec, from the last probe of
    the columns, or from `CODED_TABLES` before any probe; else `exact`."""
    coded = codes_state.is_coded(table, column)
    if coded is None:
        cols = CODED_TABLES.get(table.removeprefix("loom."))
        coded = cols is not None and column in cols[0]
    return "codes_first" if coded else "exact"


def class_scan(cls: VectorClass) -> Scan:
    """The scan method of the class's base column."""
    return scan_method(*columns_of(cls)[0])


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


def _build_scope(cls: VectorClass, scope: str) -> str:
    """The scope whose `build` row says whether a scope's graph is ready: the
    namespace-wide one for a memory scope and for a conversation's agent scope, since
    one build of the namespace fills every such scope's partition; the scope's own for
    any other."""
    if cls == "memory" and scope in _MEMORY_GRAPH_SCOPES:
        return ""
    if cls == "conversations" and scope.startswith(AGENT_SCOPE):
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
    source: Literal["default", "override", "upgrade"]
    # Why `serving` differs from what the stored row asked for; None when it does not.
    reason: Reason | None
    # The graph table a scope serving `hnsw` reads (`graph_table`); None otherwise.
    table: str | None = None
    # The centroid generation an `ivf` scope reads; 0 otherwise.
    generation: int = 0
    # The band base of the scope's coded copy rows; 0 for the shared buckets.
    band: int = 0
    # What serves a graph scope while its graph cannot.
    fallback: Literal["copy", "exact"] = "exact"


async def method_for(
    org: str, ns: str, cls: VectorClass, scope: str = "", *, spec: vi.IndexSpec
) -> MethodState:
    """The method of (class, namespace, scope) from the state rows of `spec`, the plane's
    spec whose state table holds the class's slots. An unreadable state serves the
    class's scan, which is always correct."""
    return method_from(await state.slot_values(spec, org), ns, cls, scope)


def method_from(
    values: state.SlotValues | None, ns: str, cls: VectorClass, scope: str = ""
) -> MethodState:
    """`method_for` over an org's slot values as `state.slot_values` read them, for a
    caller that resolves many namespaces from one read; None, an unread state, serves
    the class's scan."""
    scan = class_scan(cls)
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
    raw = values.get((ns, slot("method", cls, scope)), "")
    if scope and not raw:  # a scope with no row of its own takes the namespace-wide row
        raw = values.get((ns, slot("method", cls)), "")
    if raw == _CLEARED:  # no override, and no namespace-wide fallback
        raw = ""
    stored = raw or class_default(cls)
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
    serving: Method = method
    phase: MethodPhase = "ready"
    if method not in SERVED[cls]:
        serving, reason = scan, "method_not_served"
    elif method == "hnsw":
        build_slot = (ns, slot("build", cls, _build_scope(cls, scope)))
        build = values.get(build_slot, "")
        if build != vi.READY:
            phase, reason = _NOT_READY.get(build, _QUEUED)
            if build_slot in values.serving_graphs:
                reason = None  # the graph the build replaces serves until its swap
            else:
                serving = scan
    return MethodState(
        cls,
        scope,
        configured=method,
        serving=serving,
        phase=phase,
        source="override" if raw else "default",
        reason=reason,
        table=graph_table(values, ns, cls) if serving == "hnsw" else None,
    )


def graph_table(values: state.SlotValues, ns: str, cls: VectorClass) -> str:
    """The graph table the namespace's index of `cls` is in: the one its `table/<cls>`
    row names, else the class's first, where every index built before a class had more
    is."""
    graph = CLASS_TABLES[cls][0].graph
    placed = values.get((ns, slot("table", cls)), "")
    return placed if placed in graph else graph[0]
