"""Confirmed publication under the Postgres authority on a replicated ClickHouse
(`server.core.unconfirmed`, `server.memory.store.visibility`): a lane clears its send once
a confirm sees it on every replica, else with unconfirmed markers at its budget; a sweep
deletes a marker once every replica shows its row; the barrier reads the markers; boot
refuses a replicated engine with no cluster listing its replicas; the erasure census
names the table."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from server.core import pg, unconfirmed
from server.memory.app import pg_admission, pg_delivery
from server.memory.app.search import pg_validation
from server.memory.store import pg_memory, pg_publish, visibility
from server.observability import pg_pipeline
from server.settings import settings

LISTING = unconfirmed.Listing("c", 2, False, {"memory": None, "memory_embeddings": None})
IDENTITY = {"org": "o", "namespace": "n", "agent": "a", "user_id": "-", "session_id": "-"}


def _row(key: str, version: int) -> dict[str, Any]:
    return {**IDENTITY, "memory_key": key, "version": version}


class _Replicas:
    """A cluster's replicas, each the newest version its plain read shows of a key, by
    (table, key). Answers a confirm as `clusterAllReplicas` does: a row per replica and
    table, with the (index, version) of each listed key it holds."""

    def __init__(self, count: int = 2) -> None:
        self.shows: list[dict[tuple[str, tuple[str, ...]], int]] = [{} for _ in range(count)]
        self.statements = 0

    def land(self, replica: int, table: str, row: dict[str, Any], version: int = -1) -> None:
        w = visibility.witness(table, row)
        self.shows[replica][(table, w.key)] = w.version if version < 0 else version

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.statements += 1
        assert "clusterAllReplicas({cluster:String}" in sql and "skip_unavailable_shards" in sql
        assert "select_sequential_consistency = 0" in sql and "FINAL" not in sql
        out = []
        n = 0
        while f"t{n}" in params:
            table, keys = params[f"t{n}"], [tuple(map(str, k)) for k in params[f"w{n}"]]
            for r, shows in enumerate(self.shows):
                seen = [
                    (i, shows[(table, k)]) for i, k in enumerate(keys, 1) if (table, k) in shows
                ]
                out.append({"t": table, "h": f"r{r}", "seen": seen})
            n += 1
        return out


@pytest.fixture
def replicas(monkeypatch: pytest.MonkeyPatch) -> _Replicas:
    """Two self-managed replicas, listed."""
    found = _Replicas()
    monkeypatch.setattr(visibility, "_default_client", lambda: found)
    unconfirmed._listing[:] = [LISTING]
    return found


# The confirm


async def test_a_row_one_replica_of_two_shows_is_not_confirmed(replicas: _Replicas) -> None:
    row = _row("k", 3)
    replicas.land(0, "memory", row)
    assert not await visibility.confirm([("memory", [row])], LISTING)
    replicas.land(1, "memory", row)
    assert await visibility.confirm([("memory", [row])], LISTING)
    assert replicas.statements == 2  # one statement a confirm


async def test_a_witness_shown_newer_has_each_row_of_its_part_looked_for(
    replicas: _Replicas,
) -> None:
    """The part's newest row stands for it, unless a replica shows a newer version of its
    key, which a later part may have brought: then every row of the part is looked for."""
    rows = [_row("k1", 3), _row("k2", 2)]
    replicas.land(0, "memory", rows[0])
    replicas.land(0, "memory", rows[1])
    replicas.land(1, "memory", rows[0], version=5)
    assert not await visibility.confirm([("memory", rows)], LISTING)
    replicas.land(1, "memory", rows[1])
    assert await visibility.confirm([("memory", rows)], LISTING)


async def test_an_answer_from_fewer_replicas_than_listed_confirms_nothing(
    replicas: _Replicas,
) -> None:
    replicas.shows.pop()
    row = _row("k", 1)
    replicas.land(0, "memory", row)
    assert not await visibility.confirm([("memory", [row])], LISTING)


async def test_the_confirm_binds_typed_keys_one_block_a_table(replicas: _Replicas) -> None:
    witnesses = [
        visibility.Witness("memory_chunks", ("o", "n", "s", "7", "h"), 0),
        visibility.Witness("memory", ("o", "n", "a", "-", "-", "k"), 2),
    ]
    sent: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append((sql, params))
            return []

    assert await visibility.shown(witnesses, LISTING, ch=_CH()) is None
    ((sql, params),) = sent
    assert sql.count("clusterAllReplicas") == 2 and " UNION ALL " in sql
    assert "Array(Tuple(String, String, String, UInt32, String))" in sql
    assert "toUInt64(0)" in sql and "max(version)" in sql
    assert params["w0"] == [("o", "n", "s", 7, "h")] and params["cluster"] == "c"


# A lane's send


@pytest.fixture
def lane(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`_publish`'s stores faked: what it clears and with what, and the confirms' outcomes."""
    seen: dict[str, Any] = {"cleared": [], "completed": [], "held": [], "confirms": []}

    async def publish_rows(rows: Any, audits: Any, seqs: Any, **kw: Any) -> None:
        seen["held"].append(kw["held"])

    async def nothing(*a: Any, **kw: Any) -> None:
        return None

    async def none_held(*a: Any, **kw: Any) -> set[Any]:
        return set()

    async def heads(claims: list[Any], deadline: float) -> list[Any]:
        return claims

    async def documents(claims: list[Any], *, stub: bool = False) -> list[dict[str, Any]]:
        return [dict(c.row) for c in claims]

    async def admit(rows: list[dict[str, Any]], *, ch: Any) -> list[dict[str, Any]]:
        return rows

    async def complete_each(clears: list[pg_memory.Clear]) -> None:
        seen["cleared"] += clears

    async def complete(seqs: Any, done: int, **kw: Any) -> None:
        seen["completed"].append(done)

    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    monkeypatch.setattr("server.memory.app.embed_queue.queue_written", nothing)
    monkeypatch.setattr("server.memory.store.insert_embedding_rows", admit)
    monkeypatch.setattr("server.memory.app.after_write.index_late_rows", lambda *a, **k: None)
    monkeypatch.setattr(pg_publish, "publish_rows", publish_rows)
    monkeypatch.setattr(pg_publish, "held_document_keys", none_held)
    monkeypatch.setattr(pg_publish, "retire_decision_records", nothing)
    monkeypatch.setattr(pg_delivery, "_still_heads", heads)
    monkeypatch.setattr(pg_delivery, "_search_documents", documents)
    monkeypatch.setattr(pg_delivery, "_retire_old_vectors", nothing)
    monkeypatch.setattr(pg_memory, "complete_each", complete_each)
    monkeypatch.setattr(pg_memory, "complete", complete)
    monkeypatch.setattr(pg_pipeline, "record_confirm", lambda o, _ms: seen["confirms"].append(o))
    monkeypatch.setattr(settings, "pg_publish_confirm_budget_ms", 60)
    return seen


def _claim(row: dict[str, Any]) -> pg_memory.Claimed:
    owed = pg_memory.MEMORY_ROW | pg_memory.SEARCH_DOC | pg_memory.AUDIT_ROW
    return pg_memory.Claimed(
        org="o",
        namespace="n",
        seq=1,
        targets=owed,
        lease_token=7,
        attempts=0,
        row=row,
        audit={},
        deadline=time.monotonic() + 30,
    )


async def test_a_send_one_replica_of_two_shows_within_the_budget_is_marked_not_cleared(
    replicas: _Replicas, lane: dict[str, Any]
) -> None:
    row = _row("k", 3)
    replicas.land(0, "memory", row)
    replicas.land(0, "memory_embeddings", row)
    started = time.monotonic()
    assert await pg_delivery._publish([_claim(row)], confirm=True) == 1
    assert time.monotonic() - started >= 0.06  # it asked until the budget's end
    # The memory row is held back from `publish_rows` and cleared with the document.
    assert lane["held"] == [pg_memory.MEMORY_ROW] and lane["completed"] == []
    assert lane["cleared"] == [
        pg_memory.Clear(("o", "n", 1), pg_memory.MEMORY_ROW, 7, 0),
        pg_memory.Clear(("o", "n", 1), pg_memory.SEARCH_DOC, 7, 0),
    ]
    assert lane["confirms"] == ["marked"]


async def test_a_send_every_replica_shows_is_cleared_with_no_marker(
    replicas: _Replicas, lane: dict[str, Any]
) -> None:
    row = _row("k", 3)
    for r in (0, 1):
        replicas.land(r, "memory", row)
        replicas.land(r, "memory_embeddings", row)
    assert await pg_delivery._publish([_claim(row)], confirm=True) == 1
    assert [c.confirmed for c in lane["cleared"]] == [pg_memory.MEMORY_ROW, pg_memory.SEARCH_DOC]
    assert lane["confirms"] == ["confirmed"] and replicas.statements == 1


async def test_a_send_cut_in_its_confirm_or_its_documents_clears_its_rows_with_markers(
    replicas: _Replicas, lane: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The memory rows `publish_rows` held back are cleared, marked, before the error is
    raised: a send cut at its claims' deadline mid-confirm, or one whose documents fail."""
    monkeypatch.setattr(settings, "pg_publish_confirm_budget_ms", 5000)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await pg_delivery._publish([_claim(_row("k", 3))], confirm=True)
    assert lane["completed"] == [pg_memory.MEMORY_ROW] and lane["cleared"] == []

    async def refused(rows: list[dict[str, Any]], *, ch: Any) -> list[dict[str, Any]]:
        raise RuntimeError("documents refused")

    monkeypatch.setattr("server.memory.store.insert_embedding_rows", refused)
    with pytest.raises(RuntimeError, match="documents refused"):
        await pg_delivery._publish([_claim(_row("k", 4))], confirm=True)
    assert lane["completed"] == [pg_memory.MEMORY_ROW] * 2 and lane["cleared"] == []


async def test_a_help_or_one_server_sends_no_confirm(
    replicas: _Replicas, lane: dict[str, Any]
) -> None:
    """An admission's help or a reconcile (no `confirm`) clears as a flush does, leaving
    its markers (`pg_memory.complete`); on one server a lane does the same, and marks
    nothing."""
    assert await pg_delivery._publish([_claim(_row("k", 3))]) == 1
    unconfirmed._listing[:] = [None]
    assert await pg_delivery._publish([_claim(_row("k", 3))], confirm=True) == 1
    assert lane["held"] == [0, 0] and lane["cleared"] == []
    assert lane["completed"] == [pg_memory.SEARCH_DOC, pg_memory.SEARCH_DOC]
    assert replicas.statements == 0 and lane["confirms"] == []


# The sweep


async def test_the_sweep_deletes_a_marker_once_every_replica_shows_its_version(
    monkeypatch: pytest.MonkeyPatch, replicas: _Replicas
) -> None:
    def stored(i: int, table: str, key: str, version: int, age_s: float) -> unconfirmed.Stored:
        witness = unconfirmed.witness_of(table, _row(key, version))
        return unconfirmed.Stored(i, unconfirmed.Marker("o", "n", table, witness, version), age_s)

    markers = [
        stored(1, "memory", "both", 3, 1.0),
        stored(2, "memory", "one", 3, 1.0),
        stored(3, "memory", "newer", 3, 1.0),
        stored(4, "memory", "gone", 3, 1000.0),
        stored(5, "memory", "young", 3, 1.0),
        stored(6, "memory_embeddings", "old-on-one", 3, 1000.0),
    ]
    for r in (0, 1):
        replicas.land(r, "memory", _row("both", 3))
        replicas.land(r, "memory", _row("newer", 3), version=4 + r)
    replicas.land(0, "memory", _row("one", 3))
    replicas.land(1, "memory_embeddings", _row("old-on-one", 3))
    deleted: list[int] = []
    readings: list[tuple[int, float | None]] = []

    async def oldest(limit: int) -> list[unconfirmed.Stored]:
        assert limit == visibility.SWEEP_ROWS == 1000
        return markers

    async def delete(gone: list[unconfirmed.Stored]) -> None:
        deleted.extend(s.id for s in gone)

    monkeypatch.setattr(unconfirmed, "oldest", oldest)
    monkeypatch.setattr(unconfirmed, "delete", delete)
    monkeypatch.setattr(pg, "insert_bound_s", lambda: 80.0)
    monkeypatch.setattr(pg_pipeline, "set_unconfirmed", lambda n, age: readings.append((n, age)))
    assert await visibility.sweep(LISTING) == 3
    # Shown on every replica at its version or newer, or on none past the insert bound
    # (an erased row, or one that never landed); one replica alone keeps it.
    assert deleted == [1, 3, 4]
    assert readings == [(6, 1.0)] and replicas.statements == 1


async def test_a_direct_writes_marker_is_swept_once_the_confirm_sees_its_rows(
    monkeypatch: pytest.MonkeyPatch, replicas: _Replicas
) -> None:
    chunk = {**IDENTITY, "chunk_index": 2, "content_sha256": "h"}
    (marker,) = unconfirmed.direct_markers("loom.memory_chunks", [chunk], LISTING)
    deleted: list[int] = []

    async def oldest(limit: int) -> list[unconfirmed.Stored]:
        return [unconfirmed.Stored(9, marker, 1.0)]

    async def delete(gone: list[unconfirmed.Stored]) -> None:
        deleted.extend(s.id for s in gone)

    monkeypatch.setattr(unconfirmed, "oldest", oldest)
    monkeypatch.setattr(unconfirmed, "delete", delete)
    replicas.land(0, "memory_chunks", chunk)
    await visibility.sweep(LISTING)
    assert deleted == []
    replicas.land(1, "memory_chunks", chunk)
    await visibility.sweep(LISTING)
    assert deleted == [9]


async def test_a_lane_pass_sweeps_with_or_without_claims_and_a_failed_sweep_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    swept: list[unconfirmed.Listing] = []

    async def sweep(found: unconfirmed.Listing) -> int:
        swept.append(found)
        if len(swept) == 2:
            raise ConnectionError("a replica did not answer")
        return 0

    async def none_refused() -> list[str]:
        return []

    async def no_claims(*a: Any, **kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(visibility, "sweep", sweep)
    monkeypatch.setattr("server.core.org_registry.work_refused", none_refused)
    monkeypatch.setattr(pg_memory, "claim_due", no_claims)
    await pg_delivery.lane_pass()
    assert swept == []  # one server: nothing to sweep
    unconfirmed._listing[:] = [LISTING]
    await pg_delivery.lane_pass()
    await pg_delivery.lane_pass()
    assert swept == [LISTING, LISTING] and "not swept" in caplog.text


# The barrier


@pytest.fixture
def barrier(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`pg_memory.barrier` that finds a marker and nothing owed, and the marker probe."""
    seen: dict[str, Any] = {"asked": [], "probes": 0, "standing": 10**6}

    async def read(org: str, namespaces: Any, owed: int, window_s: float, **kw: Any) -> Any:
        seen["asked"].append(kw["marked"])
        return pg_memory.Barrier({}, False, marked=kw["marked"])

    async def marked_in(org: str, namespaces: Any) -> bool:
        seen["probes"] += 1
        return seen["probes"] <= seen["standing"]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "barrier", read)
    monkeypatch.setattr(pg_memory, "marked_in", marked_in)
    monkeypatch.setattr(settings, "pg_projection_wait_ms", 30)
    return seen


async def test_the_barrier_refuses_while_a_marker_stands_on_self_managed_replicas(
    barrier: dict[str, Any],
) -> None:
    unconfirmed._listing[:] = [LISTING]
    with pytest.raises(pg_admission.ProjectionBehindError):
        await pg_validation.admit("o", ["n"], stamps=False)
    barrier["probes"], barrier["standing"] = 0, 2
    assert await pg_validation.admit("o", ["n"], stamps=False) is True
    assert barrier["asked"] == [True, True]


async def test_a_marker_makes_a_read_sequential_on_shared_merge_tree_and_one_server_has_none(
    barrier: dict[str, Any],
) -> None:
    unconfirmed._listing[:] = [unconfirmed.Listing("c", 3, True, {})]
    assert await pg_validation.admit("o", ["n"], stamps=False) is True
    assert barrier["probes"] == 0
    unconfirmed._listing[:] = [None]
    assert await pg_validation.admit("o", ["n"], stamps=False) is False
    assert barrier["asked"] == [True, False]


# The listing, read at boot


class _Tables:
    """system.tables and system.clusters of one deployment."""

    def __init__(self, engine: str, shards: list[int]) -> None:
        self.engine, self.shards = engine, shards

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "system.tables" in sql:
            return [
                {"name": "memory", "engine": self.engine, "partition_key": ""},
                {"name": "memory_chunks", "engine": self.engine, "partition_key": "toYYYYMM(t)"},
            ]
        assert params == {"c": settings.ch_cluster}
        return [{"shard_num": s} for s in self.shards]


async def test_the_listing_names_the_replicas_a_confirm_asks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "c")
    assert await unconfirmed.read_listing(_Tables("ReplacingMergeTree(version)", [])) is None
    found = await unconfirmed.read_listing(_Tables("ReplicatedReplacingMergeTree", [1, 1]))
    assert found is not None and (found.cluster, found.replicas, found.shared) == ("c", 2, False)
    assert found.partitions["memory"] is None and found.partitions["memory_chunks"] is not None
    shared = await unconfirmed.read_listing(_Tables("SharedReplacingMergeTree", [1]))
    assert shared is not None and shared.shared


@pytest.mark.parametrize(
    ("cluster", "shards"),
    [("", [1, 1]), ("c", []), ("c", [1, 2])],
    ids=["unset", "empty", "shards"],
)
async def test_boot_refuses_the_postgres_authority_on_replicas_no_cluster_lists(
    monkeypatch: pytest.MonkeyPatch, cluster: str, shards: list[int]
) -> None:
    from server import boot
    from server.core import cell, pg_profile

    async def nothing(*a: Any) -> Any:
        return None

    async def no_files() -> list[str]:
        return []

    async def deployment() -> str:
        return "dep-1"

    monkeypatch.setattr(settings, "ch_cluster", cluster)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_profile, "start", no_files)
    monkeypatch.setattr(pg_profile, "require_authority", nothing)
    monkeypatch.setattr(pg_profile, "deployment_id", deployment)
    monkeypatch.setattr(boot, "SKIPPED_PG_MIGRATIONS", ())
    monkeypatch.setattr(cell, "_deployment_id", cell.deployment_id())
    monkeypatch.setattr(cell, "_code_orgs", None)
    with pytest.raises(unconfirmed.ListingMissing, match="LOOM_CH_CLUSTER"):
        await boot.require_storage_authority(_Tables("ReplicatedReplacingMergeTree", shards))


# Erasure


def test_the_erasure_census_names_the_marker_table_under_the_memory_step() -> None:
    from server.erasure.store import steps_pg

    assert steps_pg.PG_CENSUS["pg:loom.memory_unconfirmed"] == "pg_memory.delete"
    assert "pg:loom.memory_unconfirmed" in steps_pg.pg_census("user_id")
