"""Memory's coded copies (`loom.memory_ivf`, `loom.memory_chunk_ivf`): the gate, the rows a
write copies, the statements a search and the build send, when a scope serves its
clusters, and how a search plans a clustered read.

A defect these fail on: a gate that names another migration than the one that creates
both tables; a copy row for a namespace not set to `ivf`, for a stub, a tombstone or a
hidden version, a key row of another width than the value's, or a row a write files
under a cluster, outside its namespace's band, or under the band of the other copy; a
candidate read whose `WHERE` does not lead with the tenant prefix of the sort key before
the probed clusters; a dead-row delete that is not keyed, or whose wait for its replicas
is not the caller's, or a dead-row read with no bound or not paged by key; a memory
scope served from clusters while its `build` row is a graph's, building, of an older
reset or under an erasure's drop to come, or while it follows a class default of `ivf`
that no scope's row asks to build, whatever its `build` row says; a reset row's detail
parsed on a request's path where it names no drop; a clustered read that skips the
fresh tier or hides the clamp that cut its probes; and an `ivf` scope read while a
process below the copies' migration is live.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from server.core import instances
from server.core.vectors.index import domain as vi
from server.core.vectors.index import ivf, methods
from server.core.vectors.index import state as index_state
from server.memory.app import vector_ivf_build as ivf_build
from server.memory.app.retrieval import memory_vector_leg as leg
from server.memory.domain import vector_copy as copies
from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SearchQuery
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.memory.store import copy_writes
from server.memory.store import vector_copy as store
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
ORG, NS = "acme", "team"
NOW = datetime(2026, 1, 2, 3, 4, 5, 678000)


def _version(**over: Any) -> dict[str, Any]:
    """A `loom.memory_embeddings` row of a servable version with both vectors."""
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "agent": "bot",
        "user_id": "u-1",
        "session_id": "-",
        "scope": "private",
        "embedding_model": "m",
        "memory_key": "deploy_window",
        "version": 7,
        "created_at": NOW,
        "embedding": [0.1, 0.2, 0.3],
        "embedding_dim": 3,
        "memory_key_embedding": [0.3, 0.2, 0.1],
        "memory_key_embedding_dim": 3,
        "status": "active",
        "memory_type": "fact",
        "tombstoned_at": None,
    }
    return {**row, **over}


def _chunk(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "agent": "bot",
        "user_id": "u-1",
        "session_id": "s-1",
        "embedding_model": "m",
        "chunk_index": 2,
        "content_sha256": "a" * 64,
        "created_at": NOW,
        "embedding": [0.1, 0.2, 0.3],
        "embedding_dim": 3,
        "tombstoned_at": None,
    }
    return {**row, **over}


# The one namespace set to `ivf`, whose copies hold the band from partition 64.
IVF_BANDS = {(ORG, NS): 64}


def test_the_gate_is_the_migration_that_creates_both_copies() -> None:
    (path,) = (ROOT / "schemas" / "migrations").glob(f"{copies.MEMORY_COPY_MIGRATION}_*.sql")
    text = path.read_text()
    for table in (copies.COPY_TABLE, copies.CHUNK_COPY_TABLE):
        assert f"CREATE TABLE IF NOT EXISTS {table}\n" in text


def test_a_servable_version_takes_a_value_row_and_a_key_row_in_the_fresh_tier() -> None:
    value, key = copies.copy_rows([_version()], bands=IVF_BANDS, key_leg=True)
    assert (value["leg"], value["embedding"]) == ("value", [0.1, 0.2, 0.3])
    assert (key["leg"], key["embedding"]) == ("key", [0.3, 0.2, 0.1])
    for row in (value, key):
        assert (row["set_id"], row["cid"], row["band"]) == (0, 0, 64)
        assert (row["memory_key"], row["version"], row["scope"]) == ("deploy_window", 7, "private")
        assert "embedding_dim" not in row and "status" not in row


@pytest.mark.parametrize(
    "over",
    [
        {"namespace": "other"},  # a namespace not set to `ivf`
        {"embedding": [], "embedding_dim": 0},  # a stub
        {"tombstoned_at": NOW},
        {"status": "superseded"},
    ],
    ids=["not-ivf", "stub", "tombstone", "unserved-status"],
)
def test_a_version_a_search_cannot_serve_takes_no_row(over: dict[str, Any]) -> None:
    assert copies.copy_rows([_version(**over)], bands=IVF_BANDS, key_leg=True) == []


def test_a_key_vector_of_another_width_or_before_the_key_leg_takes_no_key_row() -> None:
    narrow = _version(memory_key_embedding=[0.5, 0.5], memory_key_embedding_dim=2)
    assert [r["leg"] for r in copies.copy_rows([narrow], bands=IVF_BANDS, key_leg=True)] == [
        "value"
    ]
    assert [r["leg"] for r in copies.copy_rows([_version()], bands=IVF_BANDS, key_leg=False)] == [
        "value"
    ]


def test_a_chunk_row_takes_a_copy_row_unless_it_is_no_live_chunk_with_a_vector() -> None:
    (row,) = copies.chunk_copy_rows([_chunk()], bands=IVF_BANDS)
    assert (row["set_id"], row["cid"], row["band"], row["created_at"]) == (0, 0, 64, NOW)
    assert row["content_sha256"] == "a" * 64 and "embedding_dim" not in row
    for over in (
        {"tombstoned_at": NOW},
        {"created_at": None},
        {"embedding": [], "embedding_dim": 0},
        {"namespace": "other"},
    ):
        assert copies.chunk_copy_rows([_chunk(**over)], bands=IVF_BANDS) == [], over


async def test_a_write_files_each_copys_rows_under_the_band_its_band_row_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The org's cached state: `team` set to `ivf`, its memory copy in the band from 72 and
    its chunk copy in none yet; `held` set to `ivf`, its memory copy held to the shared
    buckets; `other` not set to `ivf`, with a band row a sweep has not emptied yet."""
    values = index_state.SlotValues(
        {
            ("team", vi.METHOD): vi.IVF,
            ("team", copy_writes.BAND_SLOT): "72",
            ("held", vi.METHOD): vi.IVF,
            ("held", copy_writes.BAND_SLOT): "0",
            ("other", vi.METHOD): "hnsw",
            ("other", copy_writes.BAND_SLOT): "80",
        }
    )

    async def slot_values(spec: Any, org: str) -> index_state.SlotValues:
        return values

    monkeypatch.setattr(index_state, "slot_values", slot_values)
    rows = [{"org": ORG, "namespace": ns} for ns in ("team", "held", "other")]
    facts = await copy_writes.ivf_bands(rows, MEMORY_INDEX, band_slot=copy_writes.BAND_SLOT)
    assert facts == {(ORG, "team"): 72, (ORG, "held"): 0}
    chunks = await copy_writes.ivf_bands(
        rows, MEMORY_CHUNK_INDEX, band_slot=copy_writes.CHUNK_BAND_SLOT
    )
    assert chunks == {(ORG, "team"): 0, (ORG, "held"): 0}
    assert [copies.band_of(v) for v in ("72", "0", "", "-8", "x")] == [72, 0, 0, 0, 0]
    # The build writes the rows a write reads.
    assert (ivf_build.FACTS.band_slot, ivf_build.CHUNKS.band_slot) == ("band", "band/memory/chunks")
    assert (copy_writes.BAND_SLOT, copy_writes.CHUNK_BAND_SLOT) == ("band", "band/memory/chunks")


def test_the_candidate_reads_name_the_tenant_prefix_before_the_probed_clusters() -> None:
    """The sort key leads with (org, namespace, embedding_model), then `scope` and `set_id`
    for the memory copy: the primary key narrows the read to the probed clusters' granules."""
    prefix = (
        "WHERE org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
    )
    assert (
        f"{prefix} AND scope = {{scope:String}} AND set_id = 0 AND cid IN {{cids:Array(UInt32)}}"
        in store.FACT_CANDIDATES
    )
    assert f"FROM {copies.COPY_TABLE} {prefix}" in store.FACT_CANDIDATES
    # A write's conflict read: the value rows alone, `leg` after the probed clusters.
    assert (
        f"{prefix} AND scope = {{scope:String}} AND set_id = 0 AND cid IN {{cids:Array(UInt32)}}"
        " AND leg = 'value' ORDER BY distance ASC LIMIT {c:UInt32}"
    ) in store.FACT_VALUES
    assert f"FROM {copies.CHUNK_COPY_TABLE} {prefix}" in store.CHUNK_CANDIDATES
    assert "cid IN {cids:Array(UInt32)}" in store.CHUNK_CANDIDATES
    assert "cid IN" not in store.FACTS.every_cluster


class _Recorder:
    """A client that records each statement and its parameters, and returns no row."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, params))
        return []

    async def execute(self, sql: str, params: Any = None, **kw: Any) -> int:
        self.sent.append((sql, params))
        return 0


async def test_dead_rows_are_read_in_key_order_and_deleted_by_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dead keys are read in bounded batches in key order after the last batch's, from
    below every key; a fill's delete waits until it is applied, the audit's does not."""
    assert store.DEAD_BATCH_KEYS == 10_000
    recorder = _Recorder()
    monkeypatch.setattr(store, "_default_client", lambda: recorder)
    keys = {store.FACTS: ("bot", "-", "-", "k", 1), store.CHUNKS: ("s", 1, "a" * 64, 1)}
    starts = {store.FACTS: ("", "", "", "", 0), store.CHUNKS: ("", 0, "", 0)}
    for copy, key in keys.items():
        assert f"LIMIT {store.DEAD_BATCH_KEYS}" in copy.dead_keys
        assert " ORDER BY " in copy.dead_keys and "> {after:Tuple(" in copy.dead_keys
        for after in (None, key):
            await store.dead_keys(copy, ORG, NS, model="m", scope="private", after=after)
            assert recorder.sent[-1][1]["after"] == (after or starts[copy])
        for wait in (True, False):
            await store.delete_dead(
                copy, ORG, NS, model="m", scope="private", keys=[key], wait=wait
            )
            sql = recorder.sent[-1][0]
            assert sql.startswith(f"DELETE FROM {copy.table} WHERE org = {{org:String}}")
            assert ("lightweight_deletes_sync" in sql) is not wait
            if not wait:
                assert sql.endswith("SETTINGS lightweight_deletes_sync = 0")
    assert (
        "AND scope = {scope:String} AND (agent, user_id, session_id, memory_key, version) IN "
        "{dead:Array(Tuple(String, String, String, String, UInt64))}"
    ) in store.FACTS.delete_dead
    # The moved rows' delete waits for every replica: the next batch reads what is left.
    assert "lightweight_deletes_sync" not in store.FACTS.delete_moved


def _state(*rows: dict[str, Any]) -> index_state.SlotValues:
    return index_state.SlotValues.of_rows([{"namespace": NS, **r} for r in rows])


def _built(reset: int = 0, **detail: Any) -> dict[str, Any]:
    return {
        "slot": vi.BUILD,
        "value": vi.READY,
        "detail": json.dumps({"method": vi.IVF, "reset": reset, **detail}),
    }


_METHOD = {"slot": vi.METHOD, "value": vi.IVF, "detail": "{}"}
_RESET_AT = datetime(2026, 1, 2, 3, 4, 5, 678000)
_RESET_MS = int((_RESET_AT.replace(tzinfo=UTC) - vi.EPOCH) / timedelta(milliseconds=1))


def _reset(detail: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "slot": vi.RESET,
        "value": "",
        "detail": json.dumps(detail or {"reason": vi.RESET_ERASURE}),
        "written_at": _RESET_AT,
    }


def test_a_scope_serves_its_clusters_only_from_its_own_ready_build_of_the_current_reset() -> None:
    serving = methods.method_from(_state(_METHOD, _built()), NS, "memory", "shared")
    assert (serving.serving, serving.phase, serving.reason) == ("ivf", "ready", None)
    current = methods.method_from(
        _state(_METHOD, _reset(), _built(reset=_RESET_MS)), NS, "memory", "private"
    )
    assert current.serving == "ivf"
    scan = methods.class_scan("memory")
    for rows, reason in (
        ((_METHOD,), "not_built"),
        ((_METHOD, {**_built(), "detail": json.dumps({"method": vi.HNSW})}), "not_built"),
        ((_METHOD, {**_built(), "value": vi.CLUSTERING}), "building"),
        ((_METHOD, {**_built(), "value": vi.FAILED}), "failed"),
        # A reset newer than the build's: an erasure deleted the copy, or a rebuild.
        ((_METHOD, _reset(), _built()), "not_built"),
        # An erasure's drop to come, whatever reset the build names.
        (
            (
                _METHOD,
                _reset({"reason": vi.RESET_ERASURE, "drop": vi.DROP_PENDING}),
                _built(reset=_RESET_MS),
            ),
            "not_built",
        ),
    ):
        state = methods.method_from(_state(*rows), NS, "memory", "shared")
        assert (state.configured, state.serving, state.reason) == ("ivf", scan, reason), rows
        assert state.generation == 0


def test_a_scanned_ivf_scope_names_building_unless_its_ivf_is_the_class_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a scope that follows an `ivf` class default, which no build begins for,
    # is named as building, or a set `ivf` whose build has not served is not.
    asked = methods.method_from(_state(_METHOD), NS, "memory", "shared")
    assert asked.graph_skip() == vi.SKIP_BUILDING
    monkeypatch.setattr(settings, "vector_method_default_memory", "ivf")
    default = methods.method_from(_state(), NS, "memory", "shared")
    assert (default.configured, default.source, default.graph_skip()) == ("ivf", "default", None)


def test_a_scope_that_follows_an_ivf_class_default_is_scanned_over_a_ready_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the class default's `ivf` is served by the clusters of a `ready` `ivf`
    # build row and its generation, which the branch that serves a set `ivf` reads: with
    # no scope's row asking for the copy, no write copies into it and its sweep deletes
    # it, so the default is resolved ahead of that branch.
    monkeypatch.setattr(settings, "vector_method_default_memory", "ivf")
    generation = {"slot": "generation", "value": "3:a1", "detail": "{}"}
    state = methods.method_from(_state(_built(), generation), NS, "memory", "shared")
    assert (state.configured, state.source) == ("ivf", "default")
    assert (state.serving, state.phase, state.reason) == (
        methods.class_scan("memory"),
        "queued",
        "default_not_built",
    )
    assert state.generation == 0


def test_the_chunk_copy_reads_its_own_build_row() -> None:
    chunks = {**_built(), "slot": f"{vi.BUILD}/memory/chunks"}
    values = _state(_METHOD, chunks)
    assert (NS, f"{vi.BUILD}/memory/chunks") in values.clustered
    assert (NS, vi.BUILD) not in values.clustered


def test_a_reset_rows_detail_is_parsed_only_where_it_names_a_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parsed: list[str] = []
    loads = json.loads
    monkeypatch.setattr(vi.json, "loads", lambda text: parsed.append(text) or loads(text))
    assert vi.reset_version(_reset()) == _RESET_MS and parsed == []
    assert vi.reset_version({}) == 0
    assert vi.reset_version(_reset({"reason": vi.RESET_ERASURE, "drop": vi.DROP_PENDING})) is None
    assert vi.reset_version(_reset({"reason": vi.RESET_ERASURE, "drop": vi.DROP_DONE})) == (
        _RESET_MS
    )


def _centroids(clusters: int, rows: int) -> ivf.Centroids:
    matrix = np.eye(clusters, 8, dtype=np.float32)
    ids = np.arange(1, clusters + 1, dtype=np.uint32)
    return ivf.Centroids(
        generation=3,
        matrix=matrix,
        ids=ids,
        sizes={0: 5, **{int(i): rows for i in ids}},
        band=0,
        empty=(),
        probes=2,
        codes_multiplier=6,
    )


def _q(**over: Any) -> SearchQuery:
    base: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "scope": "shared",
        "agent": "bot",
        "embedding_model": "m",
        "query_vec": [1.0] + [0.0] * 7,
        "top_k": 10,
    }
    return SearchQuery(**{**base, **over})


@pytest.fixture
def clustered(monkeypatch: pytest.MonkeyPatch):
    """A namespace whose memory method is `ivf`, its `ivf` build `ready`, every process at
    the copies' migration, and a copy that proposes two keys."""
    leg.reset_caches()
    held: dict[str, Any] = {"cents": None, "reads": [], "fleet": True}

    async def slot_values(spec: Any, org: str) -> index_state.SlotValues:
        return _state(_METHOD, _built())

    async def centroids(*args: Any) -> ivf.Centroids | None:
        return held["cents"]

    async def candidates(copy: Any, org: str, namespace: str, **kw: Any) -> list[dict]:
        held["reads"].append({"copy": copy, **kw})
        return [
            {"agent": "bot", "user_id": "-", "session_id": "-", "memory_key": k, "n": 1}
            for k in ("deploy_window", "release_day")
        ]

    async def fleet_at_cached(migration: int) -> bool:
        assert migration == copies.MEMORY_COPY_MIGRATION
        return held["fleet"]

    monkeypatch.setattr(index_state, "slot_values", slot_values)
    monkeypatch.setattr(leg.copy_routers, "centroids", centroids)
    monkeypatch.setattr(leg.copy_repo, "candidates", candidates)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    yield held
    leg.reset_caches()


class _CH:
    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        return [{"n": 100}]


async def _plan(q: SearchQuery) -> leg.MemoryLegPlan:
    where, params = _build_where(q)
    return await leg.plan_leg(q, where, params, ch=_CH())  # type: ignore[arg-type]


async def test_an_ivf_scope_hands_the_copys_keys_to_the_fact_statement(
    clustered: dict[str, Any],
) -> None:
    plan = await _plan(_q())
    assert (plan.leg.method, plan.leg.skipped) == ("ivf", None)
    assert [k[3] for k in plan.fact_keys] == ["deploy_window", "release_day"]
    (read,) = clustered["reads"]
    assert read["copy"] is store.FACTS and read["scope"] == "shared"
    assert read["cids"] is None  # a copy read as one cluster reads every cluster


async def test_a_clustered_read_probes_the_fresh_tier_and_names_its_clamp(
    clustered: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    clustered["cents"] = _centroids(clusters=4, rows=10)
    # The probes the generation's check settled on (2) pass the setting's.
    monkeypatch.setattr(settings, "vector_ivf_probes", 1)
    plan = await _plan(_q())
    (read,) = clustered["reads"]
    assert read["cids"][0] == 0 and len(read["cids"]) == 1 + 2  # the fresh tier and the probes
    assert read["multiplier"] == max(settings.vector_ivf_codes_multiplier, 6)
    assert plan.clamped is None
    # A scan threshold below the probes' rows cuts them, and the plan says by how much.
    monkeypatch.setattr(leg.thresholds, "scan_rows", lambda cls: 15)
    plan = await _plan(_q())
    read = clustered["reads"][-1]
    assert read["cids"][0] == 0 and plan.clamped == (2, 1)


async def test_an_ivf_scope_is_scanned_while_an_older_process_is_live(
    clustered: dict[str, Any],
) -> None:
    clustered["fleet"] = False
    plan = await _plan(_q())
    assert plan.leg.skipped == vi.SKIP_UNVERIFIED and plan.leg.method != "ivf"
    assert clustered["reads"] == [] and plan.fact_keys is None


def test_memory_serves_ivf() -> None:
    assert "ivf" in methods.SERVED["memory"]
    assert MEMORY_INDEX.state_table == "loom.memory_vector_state"


_CHUNKS_BUILT = {**_built(), "slot": f"{vi.BUILD}/memory/chunks"}


async def test_an_ivf_chunk_scope_proposes_its_copys_chunks_or_falls_to_the_scan(
    clustered: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stage 1 of a namespace whose chunk build is the `ivf` build's `ready` row reads the
    chunk copy: every cluster of a copy read as one, the fresh tier and the probes of a
    clustered one. A failed read is answered by the scan, which the namespace keeps for
    a while, and so is every read while a process below the copies' migration is live."""
    reads: list[dict[str, Any]] = []

    async def slot_values(spec: Any, org: str) -> index_state.SlotValues:
        return _state(_METHOD, _CHUNKS_BUILT)

    async def candidates(copy: Any, org: str, namespace: str, **kw: Any) -> list[dict]:
        reads.append({"copy": copy, **kw})
        if kw["cids"] == "fails":
            raise RuntimeError("refused")
        return [
            {"session_id": "s-1", "chunk_index": i, "sha": "a" * 64, "distance": i / 10, "n": 1}
            for i in range(2)
        ]

    monkeypatch.setattr(index_state, "slot_values", slot_values)
    monkeypatch.setattr(leg.copy_repo, "candidates", candidates)
    q = _q()

    plan = await leg.chunk_candidates(q, 10, ch=_CH())  # type: ignore[arg-type]
    assert plan.chunks == (("s-1", 0, "a" * 64, 0.0), ("s-1", 1, "a" * 64, 0.1))
    assert not plan.full
    (read,) = reads
    assert read["copy"] is store.CHUNKS and read["cids"] is None

    clustered["cents"] = _centroids(clusters=4, rows=10)
    monkeypatch.setattr(settings, "vector_ivf_probes", 1)
    await leg.chunk_candidates(q, 10, ch=_CH())  # type: ignore[arg-type]
    # The fresh tier and the probes the generation's check settled on.
    assert reads[-1]["cids"][0] == 0 and len(reads[-1]["cids"]) == 1 + 2

    async def failing(*args: Any) -> tuple[str, int, None]:
        return "fails", 1, None

    monkeypatch.setattr(leg, "_probes", failing)
    assert await leg.chunk_candidates(q, 10, ch=_CH()) == leg._CHUNK_SCAN  # type: ignore[arg-type]
    read_count = len(reads)
    assert await leg.chunk_candidates(q, 10, ch=_CH()) == leg._CHUNK_SCAN  # type: ignore[arg-type]
    assert len(reads) == read_count  # skipped, not read again

    leg.reset_caches()
    clustered["fleet"] = False
    assert await leg.chunk_candidates(q, 10, ch=_CH()) == leg._CHUNK_SCAN  # type: ignore[arg-type]
    assert len(reads) == read_count
