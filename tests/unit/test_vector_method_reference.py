"""What a set's dry run states a method would cost a scope
(`server/knowledge/domain/vector_method_reference.py`): the published benchmark row it
reads a search time from, the partitions, parts, memory, storage, build and cold-load
figures, the dead-row rebuild cadence, the shares of the memory budget, and a warning
for each figure worth a second look.

A defect these fail on: a reference invented for a width the benchmark has no row at, an
estimate that leaves out the second copy of the vectors or the graph, a router counted
past the cluster cap or for a scope read as one cluster, a cadence that ignores the
plane's dead-row rule or its age, a warning that fires on the wrong side of its
threshold or rounds its share otherwise than the figure, and another org's graphs named
to a caller who is not a platform admin.
"""

from __future__ import annotations

import math

import pytest

from server.core.numbers import percent
from server.core.vectors.index import arena, ivf
from server.core.vectors.index import domain as vi
from server.core.vectors.index.classes import DERIVED_SCOPE
from server.knowledge.domain import vector_method_reference as reference
from server.knowledge.domain import vector_search_option as rules
from server.settings import (
    VECTOR_BUDGET_SETTING,
    VECTOR_ORG_SHARE_SETTING,
    VECTOR_PART_BUDGET_SETTING,
)

GIB = 1 << 30
SCAN_SETTING = "vector_method_threshold_documents"


def _row(chunks: int, dims: int) -> reference.ReferenceRow:
    return reference.ReferenceRow(chunks, dims, 0.97, 1.0, 40.0, 400.0)


def _scope(rows: int, **over: object) -> reference.Scope:
    fields: dict[str, object] = {
        "cls": "documents",
        "scope": "",
        "rows": rows,
        "written_7d": 0,
        "dim": 3072,
        "quantization": "b1",
        "connections": 32,
        "own_parts": 0,
        "table_parts": 0,
        "dead_rows_share": 0.2,
        "dead_rows_seconds": 7 * 86400,
        "expiry_days": 0,
        "ttl_grace_s": 0,
    }
    return reference.Scope(**{**fields, **over})  # type: ignore[arg-type]


def _dry(method: str, scope: reference.Scope, **over: object) -> reference.DryRun:
    asked: dict[str, object] = {
        "budget": None,
        "platform_admin": False,
        "part_budget": 2500,
        "min_chunks": 200_000,
        "scan_rows": 2_200_000,
        "scan_setting": SCAN_SETTING,
        "target_cluster_rows": 10_000,
    }
    return reference.dry_run(method, scope, **{**asked, **over})  # type: ignore[arg-type]


def _codes(dry: reference.DryRun) -> set[str]:
    return {w.code for w in dry.warnings}


def test_a_width_without_a_row_answers_a_null_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    """The benchmark has rows at 3,072 dimensions only: a deployment at 1,536 reads no
    search time and the warning that says why, and is still offered the method."""
    monkeypatch.setattr(reference, "REFERENCE_ROWS", (_row(1_000_000, 3072),))

    assert reference.reference(chunks=1_000_000, dims=1536) is None
    assert reference.reference(chunks=1_000_000, dims=3072) == _row(1_000_000, 3072)
    narrow = _dry(vi.HNSW, _scope(1_000_000, dim=1536, quantization="b1"))
    assert narrow.p95_ms is None and "no_reference" in _codes(narrow)
    wide = _dry(vi.HNSW, _scope(1_000_000))
    assert wide.p95_ms == 40.0 and "no_reference" not in _codes(wide)
    assert _dry("codes_first", _scope(1_000_000)).p95_ms == 400.0
    # No row measures clusters, and another class reads no documents row.
    assert _dry(vi.IVF, _scope(3_000_000)).p95_ms is None
    assert _dry(vi.HNSW, _scope(1_000_000, cls="memory")).p95_ms is None


def test_the_module_ships_no_reference_row() -> None:
    assert reference.REFERENCE_ROWS == ()
    assert reference.reference(chunks=1_000_000, dims=3072) is None


def test_the_reference_is_the_row_nearest_the_namespace_in_size_at_its_width(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = (_row(250_000, 3072), _row(1_000_000, 3072), _row(5_000_000, 3072), _row(600_000, 1536))
    monkeypatch.setattr(reference, "REFERENCE_ROWS", rows)

    assert reference.reference(chunks=10, dims=3072) == rows[0]
    assert reference.reference(chunks=700_000, dims=3072) == rows[1]
    assert reference.reference(chunks=90_000_000, dims=3072) == rows[2]
    assert reference.reference(chunks=600_000, dims=3072) == rows[0]  # 350,000 from it, not 400,000
    # Two rows as near: the smaller, whose recall was measured on fewer chunks.
    assert reference.reference(chunks=625_000, dims=3072) == rows[0]


@pytest.mark.parametrize("rows", [200_000, 10_000_000])
def test_a_graph_counts_the_second_copy_of_the_vectors_and_its_links(rows: int) -> None:
    """3,072 dimensions: 6,144 bytes of column a chunk and the graph's vector of one bit
    a dimension on disk, the allocator's block model in memory, one partition and one
    merged part."""
    dry = _dry(vi.HNSW, _scope(rows, table_parts=40))

    assert dry.memory_bytes == arena.model_bytes(rows, 3072, "b1", 32)
    assert dry.storage_bytes == rows * (6144 + 384 + reference.GRAPH_LINK_BYTES_ON_DISK)
    assert dry.build_seconds == dry.rebuild_seconds == round(rows / 6000 + rows / 770)
    assert dry.cold_load_seconds == round(dry.memory_bytes / reference.COLD_LOAD_BYTES_PER_SECOND)
    assert (dry.partitions, dry.parts, dry.table_parts, dry.clusters) == (1, 1, 41, None)
    assert dry.cpu_ms_per_search is None


def test_a_graph_replaces_its_own_parts_in_the_tables_count() -> None:
    dry = _dry(vi.HNSW, _scope(300_000, own_parts=5, table_parts=40))
    assert dry.table_parts == 36


def test_one_byte_a_dimension_at_the_other_quantization() -> None:
    dry = _dry(vi.HNSW, _scope(1_000_000, dim=1024, quantization="i8"))
    assert dry.memory_bytes == arena.model_bytes(1_000_000, 1024, "i8", 32)
    assert dry.storage_bytes == 1_000_000 * (2048 + 1024 + reference.GRAPH_LINK_BYTES_ON_DISK)


@pytest.mark.parametrize("method", ["exact", "codes_first"])
def test_a_scan_costs_nothing_more(method: str) -> None:
    dry = _dry(method, _scope(10_000_000, written_7d=70_000, table_parts=40))
    assert dry.memory_bytes == dry.storage_bytes == dry.build_seconds == 0
    assert (dry.partitions, dry.parts, dry.table_parts, dry.cold_load_seconds) == (0, 0, 0, 0)
    assert dry.dead_row_rebuild_seconds is None and dry.clusters is None


def test_clusters_are_counted_as_the_build_counts_them() -> None:
    """10,000,000 rows of 3,072 dimensions at 10,000 rows a cluster want 1,000 clusters;
    the router holds a float32 centroid each, in eight partitions of the coded copy."""
    dry = _dry(vi.IVF, _scope(10_000_000, table_parts=30))

    assert dry.clusters == ivf.clusters_for(10_000_000, 10_000, 3072)[0] == 1000
    assert dry.memory_bytes == 1000 * 3072 * 4
    assert dry.storage_bytes == 0
    assert (dry.partitions, dry.parts) == (ivf.BAND_PARTITIONS, ivf.BAND_PARTITIONS)
    assert dry.table_parts == 30 + ivf.BAND_PARTITIONS
    assert dry.build_seconds == round((1000 * ivf.SAMPLE_PER_CLUSTER + 10_000_000) / 6000)
    assert dry.dead_row_rebuild_seconds is None


def test_clusters_are_capped_at_the_routers_bound() -> None:
    """Narrow vectors pass the sample's memory bound only past the router's cap."""
    rows = 40_000_000
    dry = _dry(vi.IVF, _scope(rows, dim=128, quantization="b1"), target_cluster_rows=1000)
    assert dry.clusters == ivf.MAX_CLUSTERS == 32_768
    assert dry.memory_bytes == 32_768 * 128 * 4
    # At 3,072 dimensions the training sample caps them first.
    wide = _dry(vi.IVF, _scope(rows), target_cluster_rows=1000)
    assert wide.clusters == ivf.clusters_for(rows, 1000, 3072)[0] < ivf.MAX_CLUSTERS


def test_below_the_scan_threshold_the_scope_is_read_as_one_cluster() -> None:
    dry = _dry(vi.IVF, _scope(2_199_999))

    assert dry.clusters is None and dry.memory_bytes == 0
    assert (dry.partitions, dry.parts, dry.table_parts) == (0, 0, 0)
    (warning,) = [w for w in dry.warnings if w.code == "one_cluster"]
    assert warning.setting == SCAN_SETTING and "2,200,000" in warning.text
    assert "one_cluster" not in _codes(_dry(vi.IVF, _scope(2_200_000)))


def test_a_derived_shadows_clusters_are_counted_within_its_label_sets() -> None:
    """A shadow's label set clusters on its own rows alone: set 0 and two sets of
    1,320,000 rows each, past the 2,200,000 threshold together, train none, so the scope
    is read set by set whole; a set of 3,000,000 rows takes its own 300 clusters."""
    sets = {0: 5_000_000, 1: 1_320_000, 2: 1_320_000}
    shadow = _scope(sum(sets.values()), scope=DERIVED_SCOPE, set_rows=sets)

    dry = _dry(vi.IVF, shadow)

    assert dry.clusters is None and dry.memory_bytes == 0
    (warning,) = [w for w in dry.warnings if w.code == "one_cluster"]
    assert warning.text == rules.SHADOW_ONE_CLUSTER.format(rows="2,200,000 rows")
    clustered = _dry(vi.IVF, shadow._replace(set_rows={**sets, 3: 3_000_000}))
    assert clustered.clusters == 300 and clustered.memory_bytes == 300 * 3072 * 4
    assert "one_cluster" not in _codes(clustered)


def test_a_derived_shadows_clustered_sets_are_those_at_the_threshold() -> None:
    """Each set that holds the threshold trains its own clusters, named by its rows and
    clusters in set order; set 0 and every smaller set train none, and a read takes them
    whole."""
    sets = {0: 5_000_000, 1: 1_320_000, 3: 3_000_000, 4: 2_200_000}
    clustered = reference.clustered_sets(sets, dim=3072, scan_rows=2_200_000, target=10_000)
    assert clustered == ((3_000_000, 300), (2_200_000, 220))
    assert reference.clustered_sets({0: 10}, dim=3072, scan_rows=2_200_000, target=10_000) == ()


def test_the_dead_row_cadence_reads_the_planes_rule() -> None:
    """A memory graph of 1,000,000 rows with 70,000 rows written in 7 days passes its
    half-share of dead rows in ceil(0.5 x 1,000,000 / (70,000 / 604,800)) seconds."""
    memory = _scope(1_000_000, cls="memory", written_7d=70_000, dead_rows_share=0.5)
    memory = memory._replace(dead_rows_seconds=None)
    assert _dry(vi.HNSW, memory).dead_row_rebuild_seconds == 4_320_000
    assert math.ceil(0.5 * 1_000_000 / (70_000 / 604_800)) == 4_320_000
    # A documents graph rebuilds at most 7 days after a dead row.
    documents = _scope(1_000_000, written_7d=70_000)
    assert _dry(vi.HNSW, documents).dead_row_rebuild_seconds == 7 * 86400
    busy = _scope(1_000_000, written_7d=2_000_000)
    assert _dry(vi.HNSW, busy).dead_row_rebuild_seconds == math.ceil(
        0.2 * 1_000_000 / (2_000_000 / 604_800)
    )
    # No write in 7 days, and a scan: no cadence.
    assert _dry(vi.HNSW, _scope(1_000_000)).dead_row_rebuild_seconds is None
    assert _dry("codes_first", documents).dead_row_rebuild_seconds is None


def test_below_the_size_a_graph_pays_off_from_it_is_a_warning_not_a_refusal() -> None:
    small = _dry(vi.HNSW, _scope(199_999))
    (warning,) = [w for w in small.warnings if w.code == "below_min_size"]
    assert warning.setting == "knowledge_vector_index_min_chunks"
    assert "199,999" in warning.text and "200,000" in warning.text
    assert small.memory_bytes > 0
    assert "below_min_size" not in _codes(_dry(vi.HNSW, _scope(200_000)))
    # Another class, and a scan, are not weighed against it.
    assert "below_min_size" not in _codes(_dry(vi.HNSW, _scope(10, cls="memory")))
    assert "below_min_size" not in _codes(_dry("codes_first", _scope(10)))


def test_the_budget_shares_warn_past_four_fifths() -> None:
    """The org's share is of its allowance (the share setting times the budget); the
    deployment's is of the budget. Both count the scope's own graph as replaced."""
    need = _dry(vi.HNSW, _scope(300_000)).memory_bytes
    held = reference.Budget(limit=10 * GIB, share=0.5, deployment=0, org=0, own=0)
    calm = _dry(vi.HNSW, _scope(300_000), budget=held, platform_admin=True)
    assert calm.org_share == pytest.approx(need / (5 * GIB))
    assert calm.deployment_share == pytest.approx(need / (10 * GIB))
    assert not {"budget_share", "org_share"} & _codes(calm)

    # The deployment's graphs at 81% of the budget with this one.
    deployment = int(0.81 * 10 * GIB) - need
    crowded = held._replace(deployment=deployment)
    admin = _dry(vi.HNSW, _scope(300_000), budget=crowded, platform_admin=True)
    (warning,) = [w for w in admin.warnings if w.code == "budget_share"]
    assert warning.setting == VECTOR_BUDGET_SETTING and "81%" in warning.text
    # A caller who is not a platform admin reads no figure of other orgs' graphs.
    viewer = _dry(vi.HNSW, _scope(300_000), budget=crowded)
    (warning,) = [w for w in viewer.warnings if w.code == "budget_share"]
    assert warning.text == reference.BUDGET_MOST and viewer.deployment_share is None
    # At 79% no warning.
    below = held._replace(deployment=int(0.79 * 10 * GIB) - need)
    assert "budget_share" not in _codes(_dry(vi.HNSW, _scope(300_000), budget=below))

    # The org's graphs at 90% of its allowance.
    org = held._replace(org=int(0.9 * 5 * GIB) - need)
    (warning,) = [
        w for w in _dry(vi.HNSW, _scope(300_000), budget=org).warnings if w.code == "org_share"
    ]
    assert warning.setting == VECTOR_ORG_SHARE_SETTING and "90%" in warning.text

    # The scope's own graph is replaced: rebuilding it costs the budget nothing more.
    own = held._replace(deployment=int(0.9 * 10 * GIB), own=need)
    same = _dry(vi.HNSW, _scope(300_000), budget=own, platform_admin=True)
    assert same.deployment_share == pytest.approx(0.9, abs=1e-9)


def test_an_unread_budget_answers_no_share() -> None:
    dry = _dry(vi.HNSW, _scope(300_000), platform_admin=True)
    assert dry.org_share is None and dry.deployment_share is None
    assert not {"budget_share", "org_share"} & _codes(dry)


def test_a_budget_warning_rounds_a_half_up_as_the_dry_runs_figures_do() -> None:
    """A share on a half reads one percent in the dry run's figure and in its warning: a
    format spec would round the warning's half to even, a point below the figure."""
    need = _dry(vi.HNSW, _scope(300_000)).memory_bytes
    # 33/40 of the budget and of the org's half of it with this graph.
    held = reference.Budget(
        limit=10 * GIB, share=0.5, deployment=33 * GIB // 4 - need, org=33 * GIB // 8 - need, own=0
    )
    dry = _dry(vi.HNSW, _scope(300_000), budget=held, platform_admin=True)
    assert (dry.org_share, dry.deployment_share) == (0.825, 0.825)
    assert percent(0.825) == 83
    texts = {w.code: w.text for w in dry.warnings}
    assert texts["org_share"] == reference.ORG_SHARE.format(percent="83%")
    assert texts["budget_share"] == reference.BUDGET_SHARE.format(percent="83%")


def test_the_part_budget_and_the_cold_load_warn_past_their_bounds() -> None:
    crowded = _dry(vi.HNSW, _scope(300_000, table_parts=2000))
    (warning,) = [w for w in crowded.warnings if w.code == "part_budget"]
    assert warning.setting == VECTOR_PART_BUDGET_SETTING and "2,001" in warning.text
    assert "part_budget" not in _codes(_dry(vi.HNSW, _scope(300_000, table_parts=1999)))

    big = _dry(vi.HNSW, _scope(30_000_000))
    assert big.cold_load_seconds > reference.WARN_COLD_LOAD_SECONDS
    (warning,) = [w for w in big.warnings if w.code == "cold_load"]
    assert rules.duration_text(big.cold_load_seconds) in warning.text
    assert "cold_load" not in _codes(_dry(vi.HNSW, _scope(200_000)))


def test_a_graph_whose_rows_expire_says_when_they_leave_it() -> None:
    """The window, the TTL merge grace and the audit period, each in one unit: a row
    leaves the graph by a TTL merge, else by the rebuild an audit begins."""
    expiring = _scope(300_000, expiry_days=30, ttl_grace_s=8 * 3600)
    (warning,) = [w for w in _dry(vi.HNSW, expiring).warnings if w.code == "index_rows_expire"]
    assert warning.setting is None
    assert warning.text == (
        "The graph's rows expire with their chunks, 30 days after they are written: a TTL "
        "merge of the graph table removes them, and a row still there 8 h past its expiry "
        "starts a rebuild within 1 h more."
    )
    assert "index_rows_expire" not in _codes(_dry(vi.HNSW, _scope(300_000)))
    assert "index_rows_expire" not in _codes(_dry("codes_first", expiring))


def test_a_graph_warns_of_a_scope_of_its_own() -> None:
    scoped = _scope(300_000, cls="memory", scope="shared")
    assert "scoped_graph" in _codes(_dry(vi.HNSW, scoped))
    assert "scoped_graph" not in _codes(_dry(vi.HNSW, _scope(300_000)))


@pytest.mark.parametrize("default", [vi.HNSW, vi.IVF])
def test_a_cleared_override_of_an_index_default_costs_the_scan(default: str) -> None:
    """No build reads a cleared override yet: the scope's figures are its scan's, under
    the class default it is configured with, and the first warning says so."""
    scan = _dry("codes_first", _scope(3_000_000))
    dry = reference.unbuilt_default(scan, default)  # type: ignore[arg-type]
    assert dry._replace(method="codes_first", warnings=scan.warnings) == scan
    assert dry.method == default
    assert (dry.memory_bytes, dry.build_seconds, dry.clusters) == (0, 0, None)
    codes = [w.code for w in dry.warnings]
    assert codes == ["default_not_built", *(w.code for w in scan.warnings)]
    assert rules.words(default) in dry.warnings[0].text


def test_no_warning_names_a_method_id() -> None:
    texts = [
        reference.BELOW_MIN_SIZE,
        reference.BUDGET_SHARE,
        reference.BUDGET_MOST,
        reference.ORG_SHARE,
        reference.PART_BUDGET,
        reference.COLD_LOAD,
        reference.NO_REFERENCE,
        reference.ONE_CLUSTER,
        reference.SCOPED_GRAPH,
        reference.DEFAULT_NOT_BUILT,
        reference.INDEX_ROWS_EXPIRE,
    ]
    for text in texts:
        for word in ("hnsw", "ivf", "codes_first", "brute_force", "exact"):
            assert word not in text, (word, text)


def test_every_quantization_and_connectivity_the_index_is_declared_with_has_its_bytes() -> None:
    from server.core.schema import vector_index_ddl

    declared = {q for _, q in vector_index_ddl.QUANTIZATION_BY_WIDTH}
    assert declared == set(arena.QUANTIZED_BYTES)
    assert vector_index_ddl.MAX_CONNECTIONS in arena.NODE_BYTES
