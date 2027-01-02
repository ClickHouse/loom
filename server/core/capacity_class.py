"""Capacity classes and the search bounds each vector class is sized to.

A capacity class is a size a deployment is admitted to once the class runs at that size,
one against a deployment of each memory authority, passed on its reference shape: the
bounds it admits, the SLOs it publishes, and the state of a deployment against the class
a platform admin declared for it (`capacity_class`).
Pure: no I/O. `READING_SQL` is the one statement text that reads a deployment's size,
shared by `ops.health`, `loom doctor --capacity` and the state gauges; under the
Postgres authority the ops store takes from the head the active namespaces of an org
owing the registry a delivery, in place of the org's mirror rows.

The threshold report projects a scope's latency and CPU from its share of its method
threshold, linearly from `TARGETS`: a scope at its threshold is projected at them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Literal, NamedTuple, TypedDict, cast

from server.core.numbers import percent
from server.core.vectors.index.classes import VectorClass


class Target(NamedTuple):
    """One search's bounds at the method threshold."""

    p95_ms: float
    cpu_s: float


TARGETS: Final[Mapping[VectorClass, Target]] = MappingProxyType(
    {
        "documents": Target(p95_ms=250.0, cpu_s=1.0),
        "memory": Target(p95_ms=250.0, cpu_s=0.5),
        "code": Target(p95_ms=250.0, cpu_s=1.0),
        "conversations": Target(p95_ms=250.0, cpu_s=0.5),
        "entities": Target(p95_ms=250.0, cpu_s=0.5),
        "tracker": Target(p95_ms=250.0, cpu_s=0.5),
        "other": Target(p95_ms=250.0, cpu_s=0.5),
    }
)
# The write-time conflict check's p95 bound, in milliseconds: a memory scope whose
# conflict check's wall time passes it reads past its threshold.
# not a setting: the capacity class's target, which the report's words name as 200 ms
CONFLICT_P95_MS: Final = 200.0

# Every class; the built ones, which a class run admits, are `backup_groups.CapacityClass`.
ClassName = Literal["10m", "100m", "1b", "10b", "100b"]
State = Literal["none_admitted", "within", "near_bound", "above_class"]
Mark = Literal["admitted", "not_admitted"]
BoundKind = Literal["vectors", "documents", "namespaces"]
Unit = Literal["ms", "cpu_s", "ratio", "docs_per_hour", "days"]

# Not a setting: past this share of its class's bound a deployment raises the incident
# that names the next class run. The class alert rule pins the same figure.
NEAR_SHARE: Final = 0.8
# The detail's opening with no class declared.
NONE_ADMITTED: Final = (
    "no capacity class admitted: published SLOs read not_admitted until a class run admits one"
)
# The order a tie between two shares goes in.
BOUND_KINDS: Final[tuple[BoundKind, ...]] = ("vectors", "documents", "namespaces")


@dataclass(frozen=True)
class ClassBounds:
    name: ClassName
    vectors: int
    documents: int
    # The largest collection the class run loads; judged per scope by the method
    # thresholds, shown here. None for a class no run defines yet.
    largest_collection: int | None
    namespaces: int | None
    # False: no class run admits the class yet.
    built: bool


BOUNDS: Final[Mapping[ClassName, ClassBounds]] = MappingProxyType(
    {
        "10m": ClassBounds("10m", 10_000_000, 1_000_000, 3_000_000, 10_000, True),
        "100m": ClassBounds("100m", 100_000_000, 10_000_000, 30_000_000, 10_000, True),
        "1b": ClassBounds("1b", 1_000_000_000, 100_000_000, None, None, False),
        "10b": ClassBounds("10b", 10_000_000_000, 1_000_000_000, None, None, False),
        "100b": ClassBounds("100b", 100_000_000_000, 10_000_000_000, None, None, False),
    }
)
ORDER: Final[tuple[ClassName, ...]] = tuple(BOUNDS)


def _bounds_in_force() -> dict[ClassName, dict[BoundKind, int]]:
    """The bound of each kind in force at each class. One a class leaves undefined, as 1b
    leaves the namespaces one, is the last an earlier class defines: no class run admits a
    deployment past it, so it holds a deployment above it and raises nothing."""
    table: dict[ClassName, dict[BoundKind, int]] = {}
    last: dict[BoundKind, int] = {}
    for c in BOUNDS.values():
        last = dict(last)
        for k in BOUND_KINDS:
            bound = getattr(c, k)
            last[k] = last[k] if bound is None else bound
        table[c.name] = last
    return table


IN_FORCE: Final[Mapping[ClassName, Mapping[BoundKind, int]]] = MappingProxyType(_bounds_in_force())


@dataclass(frozen=True)
class Slo:
    key: str
    label: str
    target: float
    unit: Unit
    # False: the target is a floor (recall, sync rate).
    at_most: bool


# One published SLO of one built class with its mark (`marks`); the functional form,
# because `class` is a keyword.
SloMark = TypedDict(
    "SloMark",
    {
        "class": ClassName,
        "key": str,
        "label": str,
        "target": float,
        "unit": Unit,
        "at_most": bool,
        "mark": Mark,
    },
)


# Every built class publishes these targets; an unbuilt class publishes none.
SLOS: Final[tuple[Slo, ...]] = (
    Slo("knowledge_p95_ms", "Knowledge leg p95", 1500, "ms", True),
    Slo("knowledge_p99_ms", "Knowledge leg p99", 3000, "ms", True),
    Slo("unfiltered_p95_ms", "Unfiltered, with an index", 800, "ms", True),
    Slo("permission_filtered_p95_ms", "Permission-filtered", 2000, "ms", True),
    Slo("metadata_filtered_p95_ms", "Metadata-filtered", 1500, "ms", True),
    Slo("recall_at_10", "Recall at 10", 0.95, "ratio", False),
    Slo("link_depth1_ms", "Link read, depth 1", 300, "ms", True),
    Slo("link_3hop_ms", "Link read, 3 hops", 1000, "ms", True),
    Slo("sync_docs_per_hour", "Sync rate", 100_000, "docs_per_hour", False),
    Slo("backfill_days", "Initial back-fill", 7, "days", True),
    Slo("vector_warm_p95_ms", "Warm vector leg p95", 250, "ms", True),
    Slo("vector_warm_cpu_s", "Warm vector leg CPU", 1.0, "cpu_s", True),
    Slo("vector_cold_p95_ms", "Cold vector leg p95", 1000, "ms", True),
    Slo("lexical_p95_ms", "Lexical leg p95", 500, "ms", True),
    Slo("lexical_cpu_s", "Lexical leg CPU", 1.0, "cpu_s", True),
    Slo("literal_p95_ms", "Literal leg p95", 300, "ms", True),
    Slo("memory_vector_p95_ms", "Memory vector leg", 250, "ms", True),
    Slo("memory_search_p95_ms", "memory.search p95", 1000, "ms", True),
    Slo("memory_cpu_s", "Memory CPU per search", 0.5, "cpu_s", True),
    Slo("memory_conflict_cpu_s", "Memory conflict scan CPU", 0.2, "cpu_s", True),
    Slo("code_vector_p95_ms", "Code vector leg", 250, "ms", True),
    Slo("code_search_p95_ms", "code.search p95", 1500, "ms", True),
    Slo("code_cpu_s", "Code CPU per search", 1.0, "cpu_s", True),
    Slo("conversations_vector_p95_ms", "Conversations vector leg", 250, "ms", True),
    Slo("conversations_p95_ms", "Conversations search p95", 1000, "ms", True),
    Slo("conversations_cpu_s", "Conversations CPU per search", 0.5, "cpu_s", True),
    Slo("other_vector_p95_ms", "Entities, tracker, other vector leg", 250, "ms", True),
    Slo("other_p95_ms", "Entities, tracker, other p95", 1000, "ms", True),
    Slo("other_cpu_s", "Entities, tracker, other CPU per search", 0.5, "cpu_s", True),
)

# A deployment's size, from part metadata and the active namespaces, its vectors those of
# the tables bound as `{vector_tables:Array(String)}`: what it counts, `classes.SIZED_TABLES`.
READING_SQL: Final = """
            (SELECT sumIf(rows, NOT startsWith(name, 'patch')) FROM system.parts
             WHERE database = {loom_db:String} AND active
               AND has({vector_tables:Array(String)}, table)) AS class_vectors,
            (SELECT sumIf(rows, NOT startsWith(name, 'patch')) FROM system.parts
             WHERE database = {loom_db:String} AND active
               AND table = 'documents') AS class_documents,
            (SELECT count() FROM loom.namespaces FINAL WHERE active) AS class_namespaces"""
READING_KEYS: Final = ("class_vectors", "class_documents", "class_namespaces")


@dataclass(frozen=True)
class Observed:
    # Active, non-patch part rows of the tables of corpus vectors.
    vectors: int
    # Active, non-patch part rows of `documents`.
    documents: int
    # The active namespaces.
    namespaces: int

    def of(self, kind: BoundKind) -> int:
        """The figure a bound of `kind` is judged on."""
        figure: int = getattr(self, kind)
        return figure


def parse_reading(reading: Mapping[str, Any]) -> Observed:
    """A `READING_SQL` row as the deployment's size; a missing figure reads 0."""
    vectors, documents, namespaces = (int(reading.get(k) or 0) for k in READING_KEYS)
    return Observed(vectors, documents, namespaces)


@dataclass(frozen=True)
class Judgement:
    admitted: ClassName | None
    state: State
    # The largest of the shares of the class's bounds; None with no class.
    share: float | None
    bound_used: BoundKind | None
    bound: int | None
    observed: Observed
    # The first later class whose bounds in force (`IN_FORCE`) the deployment does not
    # exceed and which, past `NEAR_SHARE`, raises the bound used; with no class admitted,
    # the first class whose bounds in force it does not exceed. None when none does.
    next_class: ClassName | None
    next_built: bool
    # The bounds past `NEAR_SHARE` that the next class does not raise, so the deployment
    # stays as near them under it. Empty with no next class.
    keeps: tuple[BoundKind, ...]
    # With no next class, the bounds that rule out every candidate: past `NEAR_SHARE`, each
    # later class leaves the deployment above it or, for the bound used, does not raise
    # it; with no class admitted, every class leaves the deployment above it. Empty with
    # a next class.
    blocks: tuple[BoundKind, ...]


def _shares(c: ClassName, seen: Observed) -> list[tuple[float, BoundKind, int]]:
    """The share of each bound in force at class `c`, in `BOUND_KINDS` order."""
    return [(seen.of(kind) / bound, kind, bound) for kind, bound in IN_FORCE[c].items()]


def _exceeds(c: ClassName, k: BoundKind, seen: Observed) -> bool:
    """Whether the deployment is above class `c`'s bound in force of kind `k`."""
    return seen.of(k) > IN_FORCE[c][k]


def _fits(c: ClassName, seen: Observed) -> bool:
    """Whether the deployment exceeds none of the bounds in force at class `c`."""
    return not any(_exceeds(c, k, seen) for k in BOUND_KINDS)


def judge(admitted: str, seen: Observed) -> Judgement:
    """The deployment of size `seen` against class `admitted` ('' for none)."""
    bounds = BOUNDS.get(cast(ClassName, admitted))
    if bounds is None:
        # The first class whose bounds the deployment does not exceed: a class run of a
        # smaller one would admit a class the deployment is already above.
        first = next((c for c in ORDER if _fits(c, seen)), None)
        # With none, the bounds the largest class leaves it above, as every class does.
        above = () if first else tuple(k for k in BOUND_KINDS if _exceeds(ORDER[-1], k, seen))
        return Judgement(
            admitted=None,
            state="none_admitted",
            share=None,
            bound_used=None,
            bound=None,
            observed=seen,
            next_class=first,
            next_built=first is not None and BOUNDS[first].built,
            keeps=(),
            blocks=above,
        )
    shares = _shares(bounds.name, seen)
    share, kind, bound = max(shares, key=lambda s: s[0])  # the first of a tie
    state: State = (
        "above_class" if share > 1.0 else "near_bound" if share > NEAR_SHARE else "within"
    )

    def raises(c: ClassName, k: BoundKind) -> bool:
        return IN_FORCE[c][k] > IN_FORCE[bounds.name][k]

    def admits(c: ClassName, k: BoundKind) -> bool:
        # Past `NEAR_SHARE` a class must also raise the bound used: no class raises 10m's
        # namespaces bound, so none is a remedy for a deployment near that bound.
        return not _exceeds(c, k, seen) and (state == "within" or k != kind or raises(c, k))

    # The next class is the first later one that admits the deployment on every bound.
    later = ORDER[ORDER.index(bounds.name) + 1 :]
    nxt = next((c for c in later if all(admits(c, k) for k in BOUND_KINDS)), None)
    near = [k for s, k, _ in shares if s > NEAR_SHARE]
    keeps = () if nxt is None else tuple(k for k in near if not raises(nxt, k))
    blocks = () if nxt else tuple(k for k in near if not any(admits(c, k) for c in later))
    return Judgement(
        admitted=bounds.name,
        state=state,
        share=share,
        bound_used=kind,
        bound=bound,
        observed=seen,
        next_class=nxt,
        next_built=nxt is not None and BOUNDS[nxt].built,
        keeps=keeps,
        blocks=blocks,
    )


def warns(j: Judgement) -> bool:
    """Whether the deployment is past `NEAR_SHARE` of its class's bound."""
    return j.state in ("near_bound", "above_class")


def marks(j: Judgement) -> list[SloMark]:
    """Every published SLO of every built class with its mark: `admitted` only for the
    admitted class while the deployment is within its bound."""
    holds = j.state in ("within", "near_bound")
    return [
        {
            "class": c.name,
            "key": s.key,
            "label": s.label,
            "target": s.target,
            "unit": s.unit,
            "at_most": s.at_most,
            "mark": "admitted" if holds and c.name == j.admitted else "not_admitted",
        }
        for c in BOUNDS.values()
        if c.built
        for s in SLOS
    ]


def next_run(j: Judgement) -> str:
    """What admits the next class, read after "the next class needs". The bench is not
    in the installed package, so the sentence cites the page that names its command."""
    nxt = j.next_class
    if nxt is None:
        wanted = f"a class that admits more {_and(j.blocks)}" if j.blocks else "a larger class"
        return f"{wanted}, and none is defined"
    run = (
        f"the {nxt} class runs, one per memory authority, on the reference shape "
        f"(docs/benchmarks/running.md), then set capacity_class to {nxt}"
        if j.next_built
        else f"the {nxt} class run, which is not built yet"
    )
    if not j.keeps:
        return run
    bounds = "bounds" if len(j.keeps) > 1 else "bound"
    return f"{run}; {nxt} does not raise the {_and(j.keeps)} {bounds}"


def _and(kinds: tuple[BoundKind, ...]) -> str:
    """Bound kinds as a list in words: `vectors`, `vectors and namespaces`."""
    *rest, last = kinds
    return f"{', '.join(rest)} and {last}" if rest else last


def detail(j: Judgement) -> str:
    """One line: the class and the observed size against each of its bounds."""
    if j.admitted is None or j.share is None or j.bound_used is None:
        return f"{NONE_ADMITTED}; {next_run(j)}"
    others = "".join(
        f"; {kind} {j.observed.of(kind):,} of {bound:,}"
        for kind, bound in IN_FORCE[j.admitted].items()
        if kind != j.bound_used
    )
    return (
        f"{j.admitted} admitted; bound used: {j.bound_used} {j.bound:,}; observed "
        f"{j.observed.of(j.bound_used):,} ({percent(j.share)}%){others}"
    )


def uncounted_detail(j: Judgement) -> str:
    """`detail` with no figure of the deployment's size: the class, and past `NEAR_SHARE`
    the `warning` the readiness reason gives any caller."""
    if j.admitted is None:
        return NONE_ADMITTED
    return f"{j.admitted} admitted; {warning(j) or f'at most {percent(NEAR_SHARE)}% of each bound'}"


def warning(j: Judgement) -> str:
    """What a deployment past `NEAR_SHARE` of its class's bound is warned of, read after
    its class, '' otherwise. It carries no count."""
    if j.state == "near_bound":
        return (
            f"past {percent(NEAR_SHARE)}% of its {j.bound_used} bound; the next class needs "
            f"{next_run(j)}"
        )
    if j.state == "above_class":
        return (
            f"past its {j.bound_used} bound; published SLOs read not_admitted; the next class "
            f"needs {next_run(j)}"
        )
    return ""


def incident_text(j: Judgement) -> str:
    """The incident of a deployment past `NEAR_SHARE` of its bound, '' otherwise. It
    carries no count: readiness reasons reach the unauthenticated readiness probe."""
    return f"capacity class {j.admitted}: {w}" if (w := warning(j)) else ""


def summary(j: Judgement) -> dict[str, object]:
    """The `capacity_class` check's data block of `ops.health`."""
    return {
        "class": j.admitted,
        "state": j.state,
        "share": None if j.share is None else round(j.share, 4),
        "bound_used": j.bound_used,
        "bound": j.bound,
        "vectors": j.observed.vectors,
        "documents": j.observed.documents,
        "namespaces": j.observed.namespaces,
        "next_class": j.next_class,
        "next_built": j.next_built,
        "next_run": next_run(j),
        "classes": [
            {
                "class": c.name,
                "built": c.built,
                "bounds": {**IN_FORCE[c.name], "largest_collection": c.largest_collection},
            }
            for c in BOUNDS.values()
        ],
        "slos": marks(j),
    }


def uncounted_summary(j: Judgement) -> dict[str, object]:
    """`summary` with no figure of the deployment's size, which counts every org's rows: no
    count or share, and the bound used and the next class only past `NEAR_SHARE`, where the
    readiness reason (`incident_text`) names them to any caller. The classes' bounds and
    the SLO marks, which read the class and the state alone, stay."""
    past = warns(j)
    return {
        **summary(j),
        "share": None,
        "vectors": None,
        "documents": None,
        "namespaces": None,
        "bound_used": j.bound_used if past else None,
        "bound": j.bound if past else None,
        "next_class": j.next_class if past else None,
        "next_built": j.next_built if past else None,
        "next_run": next_run(j) if past else "",
    }
