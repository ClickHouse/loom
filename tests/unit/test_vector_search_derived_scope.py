"""The scope `derived` of a namespace: its derived shadow's method, as
`knowledge.vector_search_set` and `knowledge.vector_search_status` take and answer it
(`server/knowledge/app/vector_search_option.py`) and as `methods.method_from` resolves
it for a read of the shadow.

A defect these fail on: a graph accepted for a shadow, whose rows a graph ranks before
the per-reader label predicate, or clusters accepted on a class whose copy holds no
shadow's rows, or before every live process drops a shadow's clusters on an erasure, and
for memory copies a shadow's memories into their label sets; a `derived` scope taken for
a class no shadow holds rows of; a memory shadow's clusters planned over another count
than the rows its build copies, or reported from another class's rows; a slot written
under the shadow's reserved name, or a build queued for a scan, or none for clusters; a
fallback set or shown for a shadow, which takes no graph; a shadow that reads the
namespace-wide row or the class default, either of which can name a graph; a status that
leaves out the scope of a class the shadow holds rows of, reads the shadow's tables in a
statement of their own beside the namespace's, lists other refusals of a shadow than the
set answers, shows a viewer its rows or refusals, or leaves a memory count running once
another has failed.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import naming
from server.core.errors import OverloadedError, PreconditionFailedError, ValidationError
from server.core.vectors.index import budget, ivf, methods, thresholds
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import (
    DERIVED_SCOPE,
    SHADOWED_CLASSES,
    SHADOWED_TABLES,
    VECTOR_CLASSES,
)
from server.knowledge.api.models_vector_search import (
    ScopeStatus,
    VectorSearchSetInput,
    VectorSearchStatusInput,
    VectorSearchStatusOutput,
)
from server.knowledge.app import vector_ivf_build
from server.knowledge.app import vector_search_option as option
from server.knowledge.domain import vector_copy
from server.knowledge.domain import vector_search_option as rules
from server.knowledge.store import vector_method_watch as watch_store
from server.memory.app import vector_index_build as memory_build
from server.memory.domain.vector_copy import MEMORY_SHADOW_MIGRATION
from server.settings import settings
from tests.unit.vector_search_world import NS, ORG, WIDTH, World, install

SHADOW = naming.shadow_of(NS)
# The classes whose scope `derived` a set writes.
SETTABLE = sorted(SHADOWED_CLASSES)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return install(monkeypatch)


async def _set(method: str, cls: str = "documents", **asked: Any) -> Any:
    body = {"org": ORG, "namespace": NS, "method": method, "vector_class": cls, **asked}
    return await option.handle_vector_search_set(
        VectorSearchSetInput(**{"scope": DERIVED_SCOPE, **body})
    )


async def _status(**asked: Any) -> VectorSearchStatusOutput:
    return await option.handle_vector_search_status(
        VectorSearchStatusInput(org=ORG, namespace=NS, **asked)
    )


def _scopes(answer: VectorSearchStatusOutput, cls: str) -> dict[str, ScopeStatus]:
    block = next(c for c in answer.classes if c.vector_class == cls)
    return {s.scope: s for s in block.scopes}


def test_the_classes_with_a_derived_scope_are_those_a_shadow_holds_rows_of() -> None:
    assert SHADOWED_CLASSES == {"documents", "memory", "conversations"}
    for cls in VECTOR_CLASSES:
        assert rules.valid_scope(cls, DERIVED_SCOPE) == (cls in SHADOWED_CLASSES)
    assert rules.invalid_scope("memory", "") == (
        "'' is not a scope of the memory class, which takes private, shared or derived."
    )


def test_a_derived_set_refuses_every_method_the_scope_does_not_serve() -> None:
    """The methods a set refuses on the scope (`rules.DERIVED_REFUSALS`) and those its
    read serves (`methods.DERIVED_METHODS`) split each shadowed class's served methods
    between them, so a method added to a class is refused or served, never accepted by
    the set and served as another."""
    assert methods.DERIVED_METHODS.isdisjoint(rules.DERIVED_REFUSALS)
    for cls in SHADOWED_CLASSES:
        served = methods.SERVED[cls]
        assert served - methods.DERIVED_METHODS == set(rules.DERIVED_REFUSALS) & served, cls


def test_the_status_lists_a_held_derived_scope_beside_the_classes_own() -> None:
    """A `derived` row lists the scope after the whole namespace of documents and
    conversations, as it does in the release before this one, which lists every scope
    that holds a row; memory lists it after its three scopes only where it is held."""
    for cls in ("documents", "conversations"):
        assert rules.listed_scopes(cls, {DERIVED_SCOPE}) == ["", DERIVED_SCOPE]
    assert rules.listed_scopes("memory", set()) == ["private", "shared", "chunks"]
    assert rules.listed_scopes("memory", {DERIVED_SCOPE}) == [
        "private",
        "shared",
        "chunks",
        DERIVED_SCOPE,
    ]


class _Rows:
    """A client whose existence read answers `rows`, keeping what it was asked."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.asked: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, statement: str, *, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.asked.append((statement, params))
        return self.rows


async def test_one_statement_reads_the_namespace_and_its_shadow() -> None:
    """The status's existence read takes each shadowed table in the shadow beside every
    class's tables in the namespace, and tells the two apart by the row's tag; a status of
    one class reads the shadow's tables of that class alone."""
    rows = [
        {"c": "code", "shadow": 0},
        {"c": "memory", "shadow": 0},
        {"c": "memory", "shadow": 1},
        {"c": "conversations", "shadow": 1},
    ]
    ch = _Rows(rows)

    found = await methods.classes_present("acme", NS, ch=ch)  # type: ignore[arg-type]

    assert found == methods.Present(
        frozenset({"code", "memory"}), frozenset({"memory", "conversations"})
    )
    [(statement, params)] = ch.asked
    assert params == {"org": "acme", "ns": NS, "shadow": SHADOW}
    assert statement.count("namespace = {shadow:String}") == len(SHADOWED_TABLES)
    ch = _Rows([{"c": "memory", "shadow": 1}])
    shadowed = await methods.shadow_classes("acme", NS, "memory", ch=ch)  # type: ignore[arg-type]
    assert shadowed == {"memory"}
    [(statement, params)] = ch.asked
    assert params == {"org": "acme", "shadow": SHADOW}
    assert "{ns:String}" not in statement
    # The shadow's tables of the class alone.
    read = [table for _, table in SHADOWED_TABLES if f"FROM {table} " in statement]
    assert read == [table for cls, table in SHADOWED_TABLES if cls == "memory"]


@pytest.mark.parametrize("cls", sorted(SHADOWED_CLASSES))
async def test_a_graph_is_refused_for_a_shadow_with_the_label_predicate(
    world: World, cls: str
) -> None:
    """A graph ranks every reader's rows before the label predicate admits any."""
    for dry_run in (True, False):
        with pytest.raises(ValidationError) as refused:
            await _set(vi.HNSW, cls, dry_run=dry_run)
        assert refused.value.extra["reason"] == rules.REASON_LABEL_PREDICATE
        assert refused.value.message == rules.LABEL_PREDICATE
    assert world.written == []


async def test_clusters_are_refused_for_a_conversations_shadow(world: World) -> None:
    """No copy of that class holds a shadow's rows, so no build clusters them."""
    for dry_run in (True, False):
        with pytest.raises(ValidationError) as refused:
            await _set(vi.IVF, "conversations", dry_run=dry_run)
        assert refused.value.extra["reason"] == "method_unavailable"
        assert refused.value.message == rules.unavailable("conversations", vi.IVF)
    assert world.written == []


@pytest.mark.parametrize("asked", [{"fallback": "copy"}, {"method": "exact", "fallback": "exact"}])
async def test_a_shadow_takes_no_fallback(world: World, asked: dict[str, str]) -> None:
    """A fallback is what a graph scope reads while its graph cannot serve, and a shadow
    takes no graph: a set that names one is refused, and the scope's status carries none
    beside the whole namespace's."""
    world.shadowed = frozenset({"documents"})
    for dry_run in (True, False):
        with pytest.raises(ValidationError) as refused:
            await option.handle_vector_search_set(
                VectorSearchSetInput(
                    org=ORG, namespace=NS, scope=DERIVED_SCOPE, dry_run=dry_run, **asked
                )
            )
        assert refused.value.extra["reason"] == "fallback_not_offered"
        assert refused.value.message == rules.DERIVED_NO_FALLBACK
    assert world.written == []
    scopes = _scopes(await _status(vector_class="documents"), "documents")
    assert scopes[""].fallback is not None and scopes[DERIVED_SCOPE].fallback is None


async def test_clusters_are_set_on_a_documents_shadow_after_their_dry_run(world: World) -> None:
    """The dry run states the shadow's own rows, that each label set is read whole until
    it holds the scan threshold, and writes nothing; the set queues the build of the
    target's scope `derived`, then writes its method row, both under the target's name,
    and the scope serves `ivf` as one cluster until a generation serves."""
    world.shadowed = frozenset({"documents"})
    world.shadow_chunks = 42

    dry = await _set(vi.IVF, dry_run=True)

    assert dry.dry_run.method == vi.IVF and not dry.changed
    [one] = [w for w in dry.dry_run.warnings if w.code == "one_cluster"]
    assert one.text == rules.SHADOW_ONE_CLUSTER.format(
        rows=f"{thresholds.scan_rows('documents'):,} rows"
    )
    assert world.written == []
    answer = await _set(vi.IVF)

    assert world.wrote() == [
        (NS, methods.SHADOW_BUILD_SLOT, vi.QUEUED),
        (NS, methods.SHADOW_METHOD_SLOT, vi.IVF),
    ]
    derived = _scopes(answer, "documents")[DERIVED_SCOPE]
    assert (derived.configured, derived.serving, derived.source) == (vi.IVF, vi.IVF, "override")
    held = methods.method_from(
        index_state.SlotValues({(NS, methods.SHADOW_METHOD_SLOT): vi.IVF}), SHADOW, "documents"
    )
    assert (held.serving, held.generation, held.reason) == (vi.IVF, 0, None)


async def test_a_shadows_dry_run_plans_clusters_within_its_label_sets(world: World) -> None:
    """Each label set clusters on its own rows alone, as the build plans them: two sets
    below the scan threshold whose rows together pass it, beside a set 0 past it, train
    no cluster, so the dry run prices no router and says each set is read whole; a set
    that holds the threshold is priced for its own clusters alone."""
    world.shadowed = frozenset({"documents"})
    threshold = thresholds.scan_rows("documents")
    below = threshold * 6 // 10
    world.shadow_sets = {0: 2 * threshold, 1: below, 2: below}
    world.shadow_chunks = sum(world.shadow_sets.values())

    dry = (await _set(vi.IVF, dry_run=True)).dry_run

    assert (dry.clusters, dry.memory_bytes) == (None, 0)
    assert "one_cluster" in {w.code for w in dry.warnings}

    world.shadow_sets[3] = threshold
    dry = (await _set(vi.IVF, dry_run=True)).dry_run

    clusters = ivf.clusters_for(threshold, settings.vector_ivf_target_cluster_rows, WIDTH)[0]
    assert dry.clusters == clusters and dry.memory_bytes > 0
    assert "one_cluster" not in {w.code for w in dry.warnings}
    assert world.written == []


async def test_clusters_on_a_shadow_wait_for_every_process_to_drop_them_on_an_erasure(
    world: World,
) -> None:
    """A process below the migration deletes a shadow's copy rows on an erasure and
    leaves its centroids: the set waits for it, and its dry run is answered."""
    world.shadowed = frozenset({"documents"})
    world.fleet_runs = vector_copy.SHADOW_CLUSTERS_MIGRATION - 1
    with pytest.raises(OverloadedError) as refused:
        await _set(vi.IVF)
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert world.written == []
    assert (await _set(vi.IVF, dry_run=True)).changed is False
    assert (await _set("exact")).changed is True
    world.fleet_runs = vector_copy.SHADOW_CLUSTERS_MIGRATION
    assert (await _set(vi.IVF)).changed is True


def _shadow_built(
    world: World,
    build: str,
    built: dict[str, Any],
    served: dict[str, Any] | None = None,
    *,
    recentre: str = "",
) -> None:
    """The target's method row of the documents scope `derived` names `ivf`, beside its
    build row of `build`, its generation row (naming generation 4 with `served`) and its
    recentre row of the scope."""
    world.shadowed = frozenset({"documents"})
    world.slots[(NS, methods.SHADOW_METHOD_SLOT)] = vi.IVF
    named = methods.generation_value(4, "ab") if served is not None else ""
    world.generation = [
        {"slot": methods.SHADOW_BUILD_SLOT, "value": build, "detail": {"method": vi.IVF, **built}},
        {"slot": methods.SHADOW_GENERATION_SLOT, "value": named, "detail": served or {}},
        {"slot": methods.SHADOW_RECENTRE_SLOT, "value": recentre, "detail": {}},
    ]


@pytest.mark.parametrize(
    ("built", "fresh"),
    [
        ({}, 7),
        ({"generation": 4, "fresh_rows": [[3, 9], [4, 1]]}, 10),
        ({"generation": 3, "fresh_rows": [[3, 9]]}, 7),
    ],
)
async def test_a_documents_shadow_serving_clusters_reports_them(
    world: World, monkeypatch: pytest.MonkeyPatch, built: dict[str, Any], fresh: int
) -> None:
    """The scope reports the generation its target's `generation` row names, with the
    clusters, recall and probes its check settled on, the rows of its label sets' fresh
    tiers, as the build row counted them last while it is of that generation, else as the
    serve did, and the clusters a delete outside the lease left to re-centre."""
    monkeypatch.setattr(settings, "vector_ivf_probes", 2)
    served = {
        "sets": [[3, 10, 13]],
        "clusters": 4,
        "probes": 3,
        "recall": 0.97,
        "fresh_rows": [[3, 5], [4, 2]],
    }
    _shadow_built(world, vi.READY, built, served, recentre="1")

    derived = _scopes(await _status(vector_class="documents"), "documents")[DERIVED_SCOPE]

    assert (derived.configured, derived.serving) == (vi.IVF, vi.IVF)
    assert (derived.generation, derived.clusters, derived.recall) == (4, 4, 0.97)
    assert derived.fresh_rows == fresh and derived.recentre_due
    assert derived.ivf is not None and derived.ivf.probes == 3
    assert (derived.reason, derived.detail) == ("", "")


async def test_a_documents_shadow_whose_check_failed_names_its_recall_and_what_is_read(
    world: World,
) -> None:
    """A failed recall check names what it measured against the floor, and that a
    reader's label sets are read whole meanwhile; no generation serves."""
    _shadow_built(world, vi.FAILED, {"reason": vi.RECALL_CHECK_FAILED, "recall": 0.81})

    derived = _scopes(await _status(vector_class="documents"), "documents")[DERIVED_SCOPE]

    assert derived.reason == vi.RECALL_CHECK_FAILED
    assert (derived.generation, derived.clusters, derived.recall) == (0, None, 0.81)
    assert derived.detail == rules.IVF_FAILED[vi.RECALL_CHECK_FAILED].format(
        recall="0.81", floor=vi.RECALL_FLOOR_METHOD, read="each label set they hold whole"
    )


async def test_a_documents_shadow_waiting_on_its_deletes_says_how_many(world: World) -> None:
    _shadow_built(world, vi.VERIFYING, {"phase": vi.PHASE_VERIFY, vector_ivf_build.WAITING: 1234})

    derived = _scopes(await _status(vector_class="documents"), "documents")[DERIVED_SCOPE]

    assert derived.reason == rules.REASON_DELETES_PENDING
    assert "1,234 deletes" in derived.detail
    assert derived.generation == 0 and not derived.recentre_due


async def test_a_clustering_documents_shadow_reports_its_progress(world: World) -> None:
    """While its build clusters, the scope reports the share of the copy's rows its
    rewrite moved; no build under way reports none."""
    built = {"phase": vi.PHASE_REWRITE, "rows": 400, "rewritten": 100}
    _shadow_built(world, vi.CLUSTERING, built)

    derived = _scopes(await _status(vector_class="documents"), "documents")[DERIVED_SCOPE]
    assert derived.progress == 25

    _shadow_built(world, vi.READY, built)
    derived = _scopes(await _status(vector_class="documents"), "documents")[DERIVED_SCOPE]
    assert derived.progress is None


async def test_a_documents_shadow_too_small_to_cluster_says_so(world: World) -> None:
    """A shadow with no label set to cluster says that each set clusters on its own once
    it holds the scan threshold, not the shadow as a whole."""
    _shadow_built(world, vi.READY, {"reason": vector_ivf_build.ONE_CLUSTER, "rows": 40})

    derived = _scopes(await _status(vector_class="documents"), "documents")[DERIVED_SCOPE]

    assert derived.reason == vector_ivf_build.ONE_CLUSTER
    assert (derived.generation, derived.clusters, derived.fresh_rows) == (0, None, 0)
    assert derived.detail == rules.SHADOW_ONE_CLUSTER.format(
        rows=f"{thresholds.scan_rows('documents'):,} rows ({thresholds.setting('documents')})"
    )


@pytest.mark.parametrize("cls", sorted(set(VECTOR_CLASSES) - SHADOWED_CLASSES))
async def test_a_class_no_shadow_holds_has_no_derived_scope(world: World, cls: str) -> None:
    with pytest.raises(ValidationError) as refused:
        await _set("exact", cls)
    assert refused.value.extra["reason"] == rules.REASON_NO_DERIVED_SCOPE
    assert refused.value.message == rules.NO_DERIVED_SCOPE.format(cls=cls)
    assert world.written == []


@pytest.mark.parametrize("cls", SETTABLE)
async def test_a_set_writes_the_targets_derived_method_row_and_queues_no_build(
    world: World, cls: str
) -> None:
    """The row is the target's, under the scope: nothing is written under the shadow's
    reserved name, and a scan has no build to queue."""
    answer = await _set("exact", cls)

    assert world.wrote() == [(NS, methods.slot("method", cls, DERIVED_SCOPE), "exact")]
    assert answer.changed
    derived = _scopes(answer, cls)[DERIVED_SCOPE]
    assert (derived.configured, derived.serving, derived.phase, derived.source) == (
        "exact",
        "exact",
        "ready",
        "override",
    )


async def test_memorys_derived_scope_reports_its_scan_with_no_row(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no row of its own the scope names `exact` where the memory default is `exact`,
    which takes the fact statement to full precision, and the memory table's scan
    otherwise, whatever the namespace's row says, and names no reason of its own."""
    world.shadowed = frozenset({"memory"})
    world.slots_of("memory")[(NS, "method")] = vi.HNSW
    for default, scan in ((vi.HNSW, methods.class_scan("memory")), ("exact", "exact")):
        monkeypatch.setattr(settings, "vector_method_default_memory", default)
        assert methods.shadow_scan("memory") == scan

        derived = _scopes(await _status(vector_class="memory"), "memory")[DERIVED_SCOPE]

        assert (derived.configured, derived.serving, derived.source) == (scan, scan, "default")
        assert derived.reason == ""


async def test_clusters_are_set_on_a_memory_shadow_after_their_dry_run(world: World) -> None:
    """The dry run plans the clusters over the rows the build copies of each label set
    (a value and a key row of each live memory), not the shadow's chunks, and writes
    nothing; the set queues the build of the target's scope `derived`, then writes its
    method row, both under the target's name. The shadow's memories are scanned until
    its build is `ready` under the target's current reset."""
    world.shadowed = frozenset({"memory"})
    world.memory_rows = 1
    world.memory_chunk_rows = 10**6
    threshold = thresholds.scan_rows("memory")
    world.shadow_sets = {0: 5, 7: threshold}

    dry = (await _set(vi.IVF, "memory", dry_run=True)).dry_run

    clusters = ivf.clusters_for(threshold, settings.vector_ivf_target_cluster_rows, WIDTH)[0]
    assert dry.method == vi.IVF and dry.clusters == clusters
    assert world.written == []
    answer = await _set(vi.IVF, "memory")

    assert world.wrote() == [
        (NS, methods.MEMORY_SHADOW_BUILD_SLOT, vi.QUEUED),
        (NS, methods.MEMORY_SHADOW_METHOD_SLOT, vi.IVF),
    ]
    derived = _scopes(answer, "memory")[DERIVED_SCOPE]
    assert (derived.configured, derived.source) == (vi.IVF, "override")
    assert derived.serving == methods.shadow_scan("memory")


async def test_clusters_on_a_memory_shadow_wait_for_every_process_to_copy_its_memories(
    world: World,
) -> None:
    """A process below the migration writes a shadow's memories with no copy row and
    leaves its centroids on an erasure: the set waits for it, and its dry run and a set
    of a scan are answered."""
    world.shadowed = frozenset({"memory"})
    world.fleet_runs = MEMORY_SHADOW_MIGRATION - 1
    with pytest.raises(OverloadedError) as refused:
        await _set(vi.IVF, "memory")
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert world.written == []
    assert (await _set(vi.IVF, "memory", dry_run=True)).changed is False
    assert (await _set("exact", "memory")).changed is True
    world.fleet_runs = MEMORY_SHADOW_MIGRATION
    assert (await _set(vi.IVF, "memory")).changed is True


async def test_a_memory_shadow_serving_clusters_reports_them(world: World) -> None:
    """A build `ready` under the target's current reset serves the clusters its
    `generation` row names: the scope reports that generation, with the clusters, recall
    and probes its check settled on and its label sets' fresh tiers as the build row
    counted them last; with no `ready` build of that reset it reports the scan."""
    world.shadowed = frozenset({"memory"})
    slots = world.slots_of("memory")
    slots[(NS, methods.MEMORY_SHADOW_METHOD_SLOT)] = vi.IVF
    built = {"method": vi.IVF, "generation": 4, "fresh_rows": [[7, 3], [9, 2]]}
    served = {"sets": [[7, 10, 13]], "clusters": 4, "probes": 3, "recall": 0.96}
    world.generation = [
        {"slot": methods.MEMORY_SHADOW_BUILD_SLOT, "value": vi.READY, "detail": built},
        {
            "slot": methods.MEMORY_SHADOW_GENERATION_SLOT,
            "value": methods.generation_value(4, "ab"),
            "detail": served,
        },
    ]

    derived = _scopes(await _status(vector_class="memory"), "memory")[DERIVED_SCOPE]

    assert derived.configured == vi.IVF
    assert (derived.generation, derived.clusters, derived.recall) == (4, 4, 0.96)
    assert derived.fresh_rows == 5 and not derived.recentre_due
    assert derived.ivf is not None and derived.ivf.probes == max(3, settings.vector_ivf_probes)


async def test_a_clustering_memory_shadow_reports_its_progress_from_one_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While its build clusters, the scope reports the share of the copy's rows its
    rewrite moved, from one read of its target's `build` and `generation` rows."""
    world.shadowed = frozenset({"memory"})
    slots = world.slots_of("memory")
    slots[(NS, methods.MEMORY_SHADOW_METHOD_SLOT)] = vi.IVF
    slots[(NS, methods.MEMORY_SHADOW_BUILD_SLOT)] = vi.CLUSTERING
    built = {"method": vi.IVF, "phase": vi.PHASE_REWRITE, "rows": 400, "rewritten": 100}
    world.generation = [
        {"slot": methods.MEMORY_SHADOW_BUILD_SLOT, "value": vi.CLUSTERING, "detail": built},
        {"slot": methods.MEMORY_SHADOW_GENERATION_SLOT, "value": "", "detail": {}},
    ]
    real = index_state.read_slots
    read: list[list[str]] = []

    async def recorded(spec: vi.IndexSpec, wanted: Any, **kw: Any) -> list[dict[str, Any]]:
        read.append(list(wanted))
        return await real(spec, wanted, **kw)

    monkeypatch.setattr(index_state, "read_slots", recorded)

    derived = _scopes(await _status(vector_class="memory"), "memory")[DERIVED_SCOPE]

    assert (derived.configured, derived.phase, derived.progress) == (vi.IVF, "clustering", 25)
    assert [s for s in read if methods.MEMORY_SHADOW_BUILD_SLOT in s] == [
        [methods.MEMORY_SHADOW_BUILD_SLOT, methods.MEMORY_SHADOW_GENERATION_SLOT]
    ]


async def test_a_shadow_follows_its_scan_whatever_the_class_default_and_namespace_row(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both can name a graph, which no shadow takes: with no row of its own the scope
    reads its scan, and `default` and `brute_force` resolve to that scan."""
    monkeypatch.setattr(settings, "vector_method_default_conversations", vi.HNSW)
    world.slots_of("conversations")[(NS, "method")] = vi.HNSW
    world.shadowed = frozenset({"conversations"})

    derived = _scopes(await _status(), "conversations")[DERIVED_SCOPE]

    assert (derived.configured, derived.serving, derived.source) == (
        "codes_first",
        "codes_first",
        "default",
    )
    assert derived.reason == ""
    answer = await _set(vi.BRUTE_FORCE, "conversations", dry_run=True)
    assert answer.dry_run.method == "codes_first"
    answer = await _set(vi.DEFAULT, "conversations", dry_run=True)
    assert answer.dry_run.method == "codes_first"
    assert world.written == []


def test_a_shadow_namespace_reads_its_targets_derived_row() -> None:
    """`method_from` of the shadow's own name reads the target's scope `derived`, and a
    graph stored there, which a newer build may write, serves the scan."""
    assert methods.state_address(SHADOW) == (NS, DERIVED_SCOPE)
    assert methods.state_address(NS) == (NS, "")
    row = (NS, methods.slot("method", "conversations", DERIVED_SCOPE))
    whole = (NS, methods.slot("method", "conversations"))

    unset = methods.method_from(index_state.SlotValues({whole: vi.HNSW}), SHADOW, "conversations")
    assert (unset.scope, unset.configured, unset.source) == (
        DERIVED_SCOPE,
        "codes_first",
        "default",
    )

    exact = methods.method_from(index_state.SlotValues({row: "exact"}), SHADOW, "conversations")
    assert (exact.configured, exact.serving, exact.source) == ("exact", "exact", "override")

    graph = methods.method_from(index_state.SlotValues({row: vi.HNSW}), SHADOW, "conversations")
    assert (graph.serving, graph.reason) == ("codes_first", "method_not_served")

    unread = methods.method_from(None, SHADOW, "conversations")
    assert unread.serving == "codes_first"


def test_a_documents_shadows_scan_is_the_copys() -> None:
    """The documents copy holds a shadow's chunks, sorted by their label set, and a search
    of a filled shadow ranks its copy rows: its scan is the copy's, codes first where the
    copy is coded."""
    assert methods.shadow_scan("documents") == methods.class_scan("documents")


def test_a_documents_shadow_reads_its_scan_whatever_the_discovery_lists() -> None:
    """The documents default is a graph the discovery asks for past a size; a shadow's
    scope reads its scan, ready, listed by the discovery's row or not."""
    discovery = {
        "namespace": "",
        "slot": vi.DISCOVERY,
        "value": "done",
        "detail": json.dumps({vi.WAITING: [SHADOW, NS], vi.OVER_BUDGET: []}),
    }
    scan = methods.shadow_scan("documents")
    for rows in ([], [discovery]):
        found = methods.method_from(index_state.SlotValues.of_rows(rows), SHADOW, "documents")
        assert (found.configured, found.serving, found.phase, found.reason) == (
            scan,
            scan,
            "ready",
            None,
        )


async def test_the_status_lists_the_derived_scope_of_each_class_the_shadow_holds(
    world: World,
) -> None:
    """Memory lists it after its three scopes, another class after the whole namespace;
    an admin reads its rows and the methods the set refuses: a graph by the label
    predicate, and clusters on conversations, which serve none. Memory's clusters are
    refused as its read-only scope refuses every method, which its reason names."""
    world.shadowed = frozenset({"memory", "conversations"})
    world.memory_rows = 30
    world.memory_chunk_rows = 5
    world.class_rows["conversations"] = 12

    answer = await _status()

    memory = next(c for c in answer.classes if c.vector_class == "memory")
    assert [s.scope for s in memory.scopes] == ["private", "shared", "chunks", DERIVED_SCOPE]
    conversations = _scopes(answer, "conversations")
    assert list(conversations) == ["", DERIVED_SCOPE]
    assert DERIVED_SCOPE not in _scopes(answer, "documents")
    # Its private and shared scopes' memories and its chunks, each counted once.
    assert memory.scopes[-1].rows == 65
    assert world.priced == [("private", False), ("shared", False)]
    assert memory.scopes[-1].reason == ""
    assert conversations[DERIVED_SCOPE].rows == 12
    assert memory.scopes[-1].refused == {vi.HNSW: rules.LABEL_PREDICATE}
    assert conversations[DERIVED_SCOPE].refused == {
        vi.HNSW: rules.LABEL_PREDICATE,
        vi.IVF: rules.unavailable("conversations", vi.IVF),
    }


async def test_a_documents_shadows_refused_clusters_are_those_the_set_answers(
    world: World,
) -> None:
    """A documents shadow's clusters are refused as on any other scope: at budget 0, which
    switches every graph and router off, and while the budget cannot be read; its graph
    by the label predicate whatever the deployment."""
    world.shadowed = frozenset({"documents"})
    world.shadow_chunks = 42
    derived = _scopes(await _status(), "documents")[DERIVED_SCOPE]
    assert derived.refused == {vi.HNSW: rules.LABEL_PREDICATE}

    world.weight = budget.Weight(limit=0, deployment=0, org=0, own=0)
    derived = _scopes(await _status(), "documents")[DERIVED_SCOPE]
    assert derived.refused == {vi.HNSW: rules.LABEL_PREDICATE, vi.IVF: rules.SWITCHED_OFF}
    for dry_run in (True, False):
        with pytest.raises(ValidationError) as off:
            await _set(vi.IVF, dry_run=dry_run)
        assert off.value.extra["reason"] == "budget_exceeded"
        assert off.value.message == rules.SWITCHED_OFF

    world.weight = RuntimeError("down")
    derived = _scopes(await _status(), "documents")[DERIVED_SCOPE]
    assert derived.refused == {vi.HNSW: rules.LABEL_PREDICATE, vi.IVF: rules.BUDGET_UNREAD}
    with pytest.raises(PreconditionFailedError) as unread:
        await _set(vi.IVF, dry_run=True)
    assert unread.value.extra["reason"] == "not_eligible"
    assert unread.value.message == rules.BUDGET_UNREAD
    assert world.written == []


def _derived_finding(cls: str, serving: str) -> list[watch_store.SlotRow]:
    """The threshold watch's rows of the class's derived scope, which it keeps under the
    target as `threshold/<class>/derived`: reported, past its exact threshold."""
    at = datetime.now(UTC)
    detail = {
        "vector_class": cls,
        "scope_kind": "derived",
        "configured": serving,
        "serving": serving,
        "share": 0.9,
        "binding": "vector_rows",
        "recommended": [],
        "scope_vectors": 270_000,
        "projected_p95_ms": 180.0,
        "cpu_ms_per_search": 360.0,
        "filtered_share": None,
        "scan_cpu_share": 0.2,
        "rate_source": "default",
        "evaluated_at": at.isoformat(),
    }
    return [
        watch_store.SlotRow(ORG, NS, f"threshold/{cls}/{DERIVED_SCOPE}", "report", detail, at),
        watch_store.SlotRow(ORG, NS, f"not_helping/{cls}/{DERIVED_SCOPE}", "clear", detail, at),
    ]


@pytest.mark.parametrize("cls", sorted(SHADOWED_CLASSES))
async def test_the_derived_scope_carries_the_watchs_finding_of_it(world: World, cls: str) -> None:
    """The watch reports a shadow under its target with scope `derived`: the status reads
    that finding on the `derived` scope alone, with the method it judged and the empty
    recommendation of a scope a scan already serves, or of memory's, which takes no set."""
    world.shadowed = frozenset({cls})
    scan = methods.shadow_scan(cls)  # type: ignore[arg-type]
    world.threshold = _derived_finding(cls, scan)

    scopes = _scopes(await _status(vector_class=cls), cls)

    found = scopes[DERIVED_SCOPE].threshold
    assert found is not None
    assert (found.threshold_state, found.evaluated_method, found.share) == ("report", scan, 0.9)
    assert (found.scope_vectors, found.recommended) == (270_000, [])
    assert all(s.threshold is None for scope, s in scopes.items() if scope != DERIVED_SCOPE)
    assert world.threshold_read == [(cls,)]


async def test_a_failed_memory_shadow_count_stops_the_others_before_it_escapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The private, shared and chunk counts run at once: the one that fails cancels the
    others, so no statement outlives the status that read them."""
    stopped: list[str] = []

    async def held(what: str) -> int:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.append(what)
            raise
        return 0

    async def graph_rows(org: str, namespace: str, scope: str, *, chunks: bool) -> int:
        if scope == "shared":
            raise RuntimeError("unreachable")
        return await held(scope)

    async def chunk_graph_rows(org: str, namespace: str) -> int:
        return await held("chunks")

    monkeypatch.setattr(memory_build, "graph_rows", graph_rows)
    monkeypatch.setattr(memory_build, "chunk_graph_rows", chunk_graph_rows)

    with pytest.raises(RuntimeError):
        await option._shadow_rows(ORG, NS, "memory")
    assert sorted(stopped) == ["chunks", "private"]


async def test_a_documents_shadow_counts_its_own_chunks(world: World) -> None:
    world.shadowed = frozenset({"documents"})
    world.shadow_chunks = 42

    derived = _scopes(await _status(vector_class="documents"), "documents")[DERIVED_SCOPE]

    assert derived.rows == 42 and derived.indexed_rows is None
    assert derived.configured == methods.shadow_scan("documents")


async def test_a_viewer_reads_the_derived_scope_without_its_rows_or_refusals(
    world: World,
) -> None:
    world.shadowed = frozenset({"conversations"})
    world.class_rows["conversations"] = 12
    world.admin = False

    derived = _scopes(await _status(), "conversations")[DERIVED_SCOPE]

    assert derived.configured == "codes_first"
    assert derived.rows is None and derived.refused == {}


async def test_a_scope_row_lists_the_derived_scope_while_the_shadow_cannot_be_read(
    world: World,
) -> None:
    world.shadowed = RuntimeError("unreachable")
    row = (NS, methods.slot("method", "conversations", DERIVED_SCOPE))
    world.slots_of("conversations")[row] = "exact"

    answer = await _status()

    assert _scopes(answer, "conversations")[DERIVED_SCOPE].configured == "exact"
    memory = next(c for c in answer.classes if c.vector_class == "memory")
    assert DERIVED_SCOPE not in {s.scope for s in memory.scopes}
