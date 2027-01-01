"""The erasure step of the document graph tables (loom.chunk_vectors and the three a
namespace's index can be placed in instead) and their staging table, through a stub
client.

A defect these fail on: a drop ClickHouse refuses above its size limit, a caller's
value rendered into the statement, a user erasure that leaves a namespace holding the
user's vectors in any of the tables, a graph table the step does not read, a graph
table list that differs from the class's, a staging partition dropped after the index
table's,
a row deleted one by one (which stops the graph of its part), an
`ALTER` issued against an empty table, a drop with no reset request before or after
it, a drop inside a fill statement's time limit, a user erasure that reads which
namespaces hold the user while a fill statement of the org can still commit, a user
erasure that sleeps a second time limit before its drop, a user erasure that drops a
partition a search may still read, a namespace erasure that leaves its index state, a
user erasure that leaves the unserved clusters an earlier copy back-fill trained on a
sample that may hold the user's vectors or deletes them under a legal hold's filter, and
a copy row deleted outside its namespace's clusters lease or before the generations but
the serving one. CH-free; the statements run on a real ClickHouse in
tests/integration/test_erasure_chunk_vectors.py.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import leases
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods, vector_centroids
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CLASS_INDEXES
from server.erasure.app import saga_steps
from server.erasure.domain.held_scope import DocFilter
from server.erasure.store import census as erasure_census
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_index_vectors as steps
from server.erasure.store.predicates import UID
from server.erasure.workers.recovery import RecoveryConfig
from server.knowledge.app import vector_ivf_maintenance
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store import vector_recentre
from server.memory.domain.vector_index import INDEX_SPECS
from server.workers import registry
from tests.unit import clickhouse_local

S = index_state.sql(DOCUMENT_INDEX)


class _StubCH:
    """Answers the partition read with `partitions`; records every statement."""

    def __init__(self, partitions: list[tuple[str, int]]) -> None:
        self.partitions = partitions
        self.reads: list[tuple[str, dict[str, Any]]] = []
        self.executed: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: Any = None, settings: Any = None
    ) -> list[dict[str, Any]]:
        self.reads.append((sql, params or {}))
        assert settings == {"use_query_condition_cache": 0}  # it decides the drop
        return [{"partition_id": pid, "n": n} for pid, n in self.partitions]

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params or {}))


_A, _B = "043f26609d5709f21cfcebdd4a4c0d07", "c710c13928c84fa5333df81d2afde458"


def test_the_drop_carries_the_size_limit_setting() -> None:
    """ClickHouse refuses a partition drop above `max_partition_size_to_drop` unless the
    statement lifts the limit; the id is bound, never rendered. Fails too when the drop
    answers once the replica it reached dropped the partition (`alter_sync` 1, the
    default), while another replica still serves its rows, or when it waits for an
    inactive replica (`replication_wait_for_inactive_replica_timeout`, 120 s by default)."""
    ch = _StubCH([(_A, 3)])
    n = asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch))
    assert n == 3
    assert ch.executed == [
        (
            "ALTER TABLE loom.chunk_vectors DROP PARTITION ID {partition_id:String} "
            "SETTINGS max_partition_size_to_drop = 0, alter_sync = 2, "
            "replication_wait_for_inactive_replica_timeout = 0",
            {"partition_id": _A},
        )
    ]
    # nothing of the scope is in the statement text
    assert "ns" not in ch.executed[0][0].split() and "'" not in ch.executed[0][0]


async def _on_a_cluster(_ch: Any) -> str:
    """The cluster a Replicated Loom database is named after."""
    return "loom"


def test_the_index_builds_drops_answer_for_the_replica_they_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The build drops copies it no longer needs: an inactive replica would fail each
    drop that waits for every replica. Fails when a drop hook of the build lists or waits
    for them, or an erasure's drop of the same tables does not. The drop of the index rows
    a knowledge write left beside an erasure (`drop_chunk_vectors_without_index`, which
    the write runs before it answers) is an erasure's."""
    ch = _StubCH([(_A, 3)])
    monkeypatch.setattr(steps, "_default_client", lambda: ch)
    monkeypatch.setattr(steps.mutations, "replica_cluster", _on_a_cluster)

    async def build() -> None:
        await saga_steps.drop_chunk_vectors_of_build("o", "ns")
        await saga_steps.drop_memory_vectors_of_build("o", "ns")
        await saga_steps.drop_memory_chunk_vectors_of_build("o", "ns")
        for cls in CLASS_INDEXES:
            await saga_steps.drop_class_vectors_of_build(cls, "o", "ns")
        await saga_steps.drop_vector_partitions_of_build("o", "ns", steps.CHUNK_TABLE, ())

    asyncio.run(build())
    built = [sql for sql, _ in ch.executed]
    assert built and set(built) <= set(steps._DROPS.values())
    assert not any("clusterAllReplicas" in sql for sql, _ in ch.reads)
    ch.executed.clear()
    asyncio.run(steps.drop_index_by_namespace("o", "ns", ch=ch))
    asyncio.run(saga_steps.drop_chunk_vectors_without_index("o", "ns"))
    erasure = (steps.CHUNK_STAGING, *steps.GRAPH_TABLES_OF[steps.CHUNK_TABLE])
    request = steps.GRAPH_TABLES_OF[steps.CHUNK_TABLE]
    every_active_replica = ", alter_sync = 2, replication_wait_for_inactive_replica_timeout = 0"
    assert [sql for sql, _ in ch.executed] == [
        steps._DROPS[table] + every_active_replica for table in (*erasure, *request)
    ]


class _HeldByAnother(_StubCH):
    """Replica 1, which the statement reaches, dropped the partition; replica 2 still
    holds its 3 rows. A listing of every replica finds it, the connected one's alone
    does not."""

    async def query_all(
        self, sql: str, params: Any = None, settings: Any = None
    ) -> list[dict[str, Any]]:
        self.reads.append((sql, params or {}))
        assert settings == {"use_query_condition_cache": 0}
        return [{"partition_id": _A, "n": 3}] if "clusterAllReplicas" in sql else []


def test_a_run_again_drops_the_partition_another_replica_still_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A drop whose wait for every replica did not end (UNFINISHED, at once while a replica
    is inactive, or the client's timeout) leaves the partition on a replica that has not
    run it. Fails when the run again lists the replica it reaches
    alone and finds nothing to drop: the step would be recorded while the other replica
    serves the rows."""
    monkeypatch.setattr(steps.mutations, "replica_cluster", _on_a_cluster)
    ch = _HeldByAnother([])
    assert asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch)) == 3
    ((sql, params),) = ch.reads
    assert "FROM clusterAllReplicas({c:String}, view(SELECT _partition_id" in sql
    assert sql.endswith("SETTINGS skip_unavailable_shards = 0") and params["c"] == "loom"
    assert ch.executed == [(steps.DROP_PARTITION + steps.EVERY_REPLICA, {"partition_id": _A})]


def test_a_replica_that_does_not_answer_the_listing_fails_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the listing answers for the replicas that did, or the one the statement
    reaches alone, and the step is recorded while the silent one may hold the rows. The
    failure is an outage (`ReplicaUnreachable`), which gives the saga's attempt back."""
    monkeypatch.setattr(steps.mutations, "replica_cluster", _on_a_cluster)

    class _Silent(_StubCH):
        """Replica 2 does not answer: a listing that asks it fails, and one that skips it
        or reads replica 1 alone finds nothing."""

        async def query_all(
            self, sql: str, params: Any = None, settings: Any = None
        ) -> list[dict[str, Any]]:
            if "clusterAllReplicas" in sql and "skip_unavailable_shards = 0" in sql:
                raise DatabaseError(
                    "Code: 279. All connection tries failed. (ALL_CONNECTION_TRIES_FAILED)"
                )
            return []

    ch = _Silent([])
    with pytest.raises(steps.mutations.ReplicaUnreachable) as raised:
        asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch))
    assert ch.executed == [] and isinstance(raised.value.__cause__, DatabaseError)


class _Inactive(_StubCH):
    """Replica 2 is inactive: it lost its Keeper session, still answers the listing of
    each table with the partitions it holds, and never applies a drop, so each drop sent
    to wait for every replica answers UNFINISHED. Keeps each error it raised."""

    def __init__(self, partitions: list[tuple[str, int]] | None = None) -> None:
        super().__init__(partitions or [(_A, 3)])
        self.errors: list[DatabaseError] = []

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params or {}))
        self.errors.append(
            DatabaseError(
                "Code: 341. DB::Exception: Timeout exceeded while waiting for replicas "
                f"['r2'] to process entry log-{len(self.errors):010d}. Probably some "
                "replicas are inactive. (UNFINISHED)"
            )
        )
        raise self.errors[-1]


@pytest.mark.parametrize("left_s", [float("inf"), 300.0], ids=["outside-a-pass", "inside-a-pass"])
def test_a_drop_an_inactive_replica_leaves_unfinished_gives_the_attempt_back(
    monkeypatch: pytest.MonkeyPatch, left_s: float
) -> None:
    """ClickHouse waits for an inactive replica 120 s by default, for each in turn, and
    for ever under a profile's -1, which inside a worker pass could hold the pass past its
    deadline. Fails when an erasure's drop, inside a pass or outside one, is sent without
    `replication_wait_for_inactive_replica_timeout = 0`, or when the UNFINISHED it then
    answers counts the saga's attempt: every erasure of a namespace with vector
    partitions would end abandoned after its attempts while a replica is down, where a
    read that replica does not answer gives the attempt back."""
    from server.erasure.app import saga

    monkeypatch.setattr(steps.mutations, "replica_cluster", _on_a_cluster)
    monkeypatch.setattr(steps.mutations, "cut_left", lambda: left_s)
    ch = _Inactive()
    with pytest.raises(steps.DropUnfinished) as raised:
        asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch))
    ((sql, _),) = ch.executed
    assert sql.endswith(", alter_sync = 2, replication_wait_for_inactive_replica_timeout = 0")
    assert raised.value.__cause__ is ch.errors[0]
    failed = saga_steps.ErasureStepError("chunk_vectors.drop", raised.value)
    assert saga._gives_back_attempt(failed)


def test_every_drop_goes_while_an_inactive_replica_leaves_them_unfinished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listing is sorted, and an inactive replica leaves every drop unfinished. Fails
    when the step stops at the first such drop: each run again would drop that partition
    alone, and the other partitions and tables would keep serving the erased rows from the
    active replicas until the inactive one is back. The step raises the first drop's
    error once, after the last drop, and gives the attempt back."""
    from server.erasure.app import saga

    monkeypatch.setattr(steps.mutations, "replica_cluster", _on_a_cluster)
    ch = _Inactive([(_A, 3), (_B, 2)])
    with pytest.raises(steps.DropUnfinished) as raised:
        asyncio.run(steps.drop_index_by_namespace("o", "ns", ch=ch))
    tables = (steps.CHUNK_STAGING, *steps.GRAPH_TABLES_OF[steps.CHUNK_TABLE])
    assert ch.executed == [
        (steps._DROPS[table] + steps.EVERY_REPLICA, {"partition_id": partition_id})
        for table in tables
        for partition_id in (_A, _B)
    ]
    assert raised.value.__cause__ is ch.errors[0]
    failed = saga_steps.ErasureStepError("chunk_vectors.drop", raised.value)
    assert saga._gives_back_attempt(failed)


def test_no_drop_starts_past_its_pass_s_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a drop starts once its worker pass's cut is reached, where it could hold
    the pass past its deadline, or when the drop it does not send counts the attempt."""
    from server.erasure.app import saga

    monkeypatch.setattr(steps.mutations, "replica_cluster", _on_a_cluster)
    monkeypatch.setattr(steps.mutations, "cut_left", lambda: 0.0)
    ch = _Inactive()
    with pytest.raises(steps.mutations.WaitCut) as raised:
        asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch))
    assert ch.executed == []
    assert saga._gives_back_attempt(saga_steps.ErasureStepError("chunk_vectors.drop", raised.value))


def test_a_refused_knowledge_write_waits_for_no_inactive_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A knowledge write an erasure refused drops the index rows it left before it answers
    (`drop_chunk_vectors_without_index`, through `chunk_writes.reset_after_erasure`).
    Fails when that drop waits for an inactive replica, which holds the write's answer
    for ClickHouse's 120 s per replica, or for ever under a profile's -1, though the
    answer does not depend on it; when it stops at the first drop the inactive replica
    leaves unfinished; or when it raises that, so the write does not read the state
    again (`test_vector_index_writes.py`)."""
    ch = _Inactive([(_A, 3), (_B, 2)])
    monkeypatch.setattr(steps, "_default_client", lambda: ch)
    monkeypatch.setattr(steps.mutations, "replica_cluster", _on_a_cluster)
    asyncio.run(saga_steps.drop_chunk_vectors_without_index("o", "ns"))
    assert ch.executed == [
        (steps._DROPS[table] + steps.EVERY_REPLICA, {"partition_id": partition_id})
        for table in steps.GRAPH_TABLES_OF[steps.CHUNK_TABLE]
        for partition_id in (_A, _B)
    ]
    assert all(
        sql.endswith("replication_wait_for_inactive_replica_timeout = 0") for sql, _ in ch.executed
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_listing_of_every_replica_runs_on_the_index_table() -> None:
    """The listing of every replica, with its cluster read as one replica's `view()`, on
    the production table. Fails on a statement ClickHouse refuses, such as an aggregate
    aliased to the column it reads."""
    sql = steps._PARTITIONS_ON_REPLICAS.format(table=steps.CHUNK_TABLE, where=steps.ORG_NS)
    one = sql.replace("clusterAllReplicas({c:String}, view(", "view(").replace(
        "_partition_id)) GROUP BY", "_partition_id) GROUP BY"
    )
    assert one != sql
    rows = clickhouse_local.run(
        [clickhouse_local.ddl("chunk_vectors")], one, {"org": "o", "ns": "ns", "c": "loom"}
    )
    assert rows == []


def test_the_partitions_are_read_under_the_scopes_own_predicate() -> None:
    ch = _StubCH([(_A, 1), (_B, 2)])
    assert asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch)) == 3
    ((sql, params),) = ch.reads
    assert sql == (
        "SELECT _partition_id AS partition_id, count() AS n FROM loom.chunk_vectors "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "GROUP BY _partition_id ORDER BY _partition_id"
    )
    assert params == {"org": "o", "ns": "ns"}
    assert [p["partition_id"] for _, p in ch.executed] == [_A, _B]

    # a list of namespaces (a namespace and its mirrors) is one read over the list
    ch = _StubCH([(_A, 1)])
    asyncio.run(steps.drop_partitions_by_namespace("o", ["a", "b"], ch=ch))
    ((sql, params),) = ch.reads
    assert "org = {org:String} AND namespace IN {ns:Array(String)}" in sql
    assert params == {"org": "o", "ns": ["a", "b"]}


@pytest.mark.parametrize(
    "partition_id",
    ["all", "", "2026-01", "ab'; DROP TABLE loom.chunks --", "0A1B", "0a1b ", "('o','n','m')"],
)
def test_a_partition_id_that_is_not_hexadecimal_is_refused(partition_id: str) -> None:
    """Refused before any drop, the well-formed ids of the same read included."""
    ch = _StubCH([(_A, 1), (partition_id, 1)])
    with pytest.raises(ValueError, match="not hexadecimal"):
        asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch))
    assert ch.executed == []


def test_the_user_scope_reads_each_namespace_that_holds_the_user() -> None:
    """The step drops every partition of each namespace of the org that holds a row of
    the user, in the index table or in the staging table a build fills, so the whole
    namespace's index leaves, not only the user's rows."""

    class _Namespaces(_StubCH):
        async def query_all(
            self, sql: str, params: Any = None, settings: Any = None
        ) -> list[dict[str, Any]]:
            self.reads.append((sql, params or {}))
            assert settings == {"use_query_condition_cache": 0}  # it decides the drop
            if "chunk_vectors_staging" in sql:
                return [{"namespace": "building"}, {"namespace": "shared"}]
            return [{"namespace": "shared"}, {"namespace": "alices"}]

    ch = _Namespaces([])
    found = asyncio.run(steps.namespaces_of_user("o", "alice", ch=ch))
    assert found == ["alices", "building", "shared"]
    # The staging table first: a build's swap and its staging drop between the two
    # reads leave the rows in a graph table, which the second read finds.
    assert [sql for sql, _ in ch.reads] == [steps.STAGING_USER_NAMESPACES, steps.USER_NAMESPACES]
    # One read over every graph table, whichever one a namespace's index was placed in.
    assert steps.USER_NAMESPACES.startswith("SELECT DISTINCT namespace FROM (SELECT namespace ")
    assert steps.USER_NAMESPACES.endswith(") ORDER BY namespace")
    for table in steps.GRAPH_TABLES_OF[steps.CHUNK_TABLE]:
        assert (
            f"SELECT namespace FROM {table} WHERE org = {{org:String}} AND user_id = {{uid:String}}"
            in steps.USER_NAMESPACES
        )
    assert [params for _, params in ch.reads] == [{"org": "o", "uid": "alice"}] * 2


def test_every_graph_table_of_each_index_has_its_own_drop() -> None:
    """The step drops in every graph table of each index, each by its own statement, the
    inventory's literals; an index is named by its first graph table."""
    assert set(steps.GRAPH_TABLES_OF) == {spec.index_table for spec in INDEX_SPECS}
    assert all(steps.GRAPH_TABLES_OF[spec.index_table] == spec.tables for spec in INDEX_SPECS)
    assert steps.GRAPH_TABLES_OF[DOCUMENT_INDEX.index_table] == DOCUMENT_INDEX.tables
    for first, graphs in steps.GRAPH_TABLES_OF.items():
        assert graphs[0] == first
        for table in graphs:
            assert steps._DROPS[table].startswith(f"ALTER TABLE {table} DROP PARTITION ID ")


def test_a_namespace_erasure_reads_and_drops_in_every_graph_table() -> None:
    """The namespace's partitions are dropped in whichever graph tables hold them: the
    staging table's first, then each graph table's, each read under the scope."""

    class _Placed(_StubCH):
        async def query_all(
            self, sql: str, params: Any = None, settings: Any = None
        ) -> list[dict[str, Any]]:
            self.reads.append((sql, params or {}))
            held = "FROM loom.chunk_vectors_3 " in sql or "FROM loom.chunk_vectors " in sql
            return [{"partition_id": _A, "n": 2}] if held else []

    ch = _Placed([])
    assert asyncio.run(steps.drop_index_by_namespace("o", "ns", ch=ch)) == 4
    read = [sql.split(" FROM ", 1)[1].split()[0] for sql, _ in ch.reads]
    assert read == [steps.CHUNK_STAGING, *steps.GRAPH_TABLES_OF[steps.CHUNK_TABLE]]
    assert [sql for sql, _ in ch.executed] == [
        steps.DROP_PARTITION + steps.EVERY_REPLICA,
        steps.DROP_PARTITION_3 + steps.EVERY_REPLICA,
    ]


def test_an_empty_table_issues_no_alter() -> None:
    for run in (
        steps.drop_partitions_by_namespace("o", "ns", ch=_StubCH([])),
        steps.drop_partitions_by_namespace("o", ["a", "b"], ch=_StubCH([])),
    ):
        assert asyncio.run(run) == 0
    ch = _StubCH([])
    asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch))
    assert len(ch.reads) == 1 and ch.executed == []


def test_no_row_of_the_table_is_deleted_one_by_one() -> None:
    """A deleted row stops ClickHouse searching the graph of its part: the module holds
    no row delete, lightweight or by mutation, and the one delete of the step is on the
    state table."""
    import inspect

    source = inspect.getsource(steps)
    assert "DELETE FROM" not in source and " DELETE WHERE" not in source
    assert "run_lightweight_delete" not in source and "run_mutation" not in source
    assert "loom.chunk_vectors" not in sum(erasure_census.STEP_ONLY_TABLES.values(), ())
    assert erasure_census.STEP_ONLY_TABLES["chunk_vectors.drop"] == ("loom.chunk_vector_state",)


def test_the_step_follows_the_chunk_step_in_both_scopes_and_owns_its_census_row() -> None:
    for saga in (saga_steps.USER_STEPS, saga_steps.NAMESPACE_STEPS):
        names = [name for name, _ in saga]
        at, drop = names.index("chunks.supersede"), names.index("chunk_vectors.drop")
        # The postings, copy, centroid and access set steps are between the two: none
        # reads the index table, so the drop still follows the chunks its rows are copies of.
        assert at < drop
        assert set(names[at + 1 : drop]) <= {
            "chunk_terms.erase",
            "chunk_ivf.recentre",
            "vector_centroids.delete",
            "vector_access_sets.delete",
        }
    assert (
        dict(saga_steps.USER_STEPS)["chunk_vectors.drop"]
        is saga_steps._step_drop_chunk_vectors_by_user
    )
    assert (
        dict(saga_steps.NAMESPACE_STEPS)["chunk_vectors.drop"]
        is saga_steps._step_drop_chunk_vectors_by_ns
    )
    (row,) = [s for s in erasure_census._CENSUS if s.table == "loom.chunk_vectors"]
    # every row counts, in both scopes
    assert row.user_pred == UID
    assert (row.ns_step, row.user_step) == ("chunk_vectors.drop", "chunk_vectors.drop")
    for scope in ("namespace", "user_id"):
        assert erasure_census.step_owners(scope)["chunk_vectors.drop"] == (
            "loom.chunk_vectors",
            "loom.chunk_vectors_2",
            "loom.chunk_vectors_3",
            "loom.chunk_vectors_4",
            "loom.chunk_vectors_staging",
        )
        assert erasure_census.steps_to_reopen({"loom.chunk_vectors": 1}, scope) == {
            "chunk_vectors.drop"
        }
    assert erasure_census.classified_tables()["loom.chunk_vector_state"] == "step_only"


# ---------------------------------------------------------------------------
# The saga step: the reset requests, the wait and the state rows
# ---------------------------------------------------------------------------


class _SagaCH:
    """The client a saga step reads and writes through: the user's namespaces, the
    pending drops, the wait, one partition per namespace in the graph table `placed`
    and one per namespace a build fills (`staged`) in the staging table; every call in
    order, the reads of the other graph tables apart."""

    def __init__(
        self,
        *,
        user: list[str] = (),
        pending: list[str] = (),
        wait_ms: int = 0,
        org_wait_ms: int = 0,
        state: int = 0,
        staged: list[str] = (),
    ) -> None:
        self.user, self.pending, self.wait_ms, self.state = user, pending, wait_ms, state
        self.org_wait_ms, self.staged = org_wait_ms, staged
        self.placed = steps.CHUNK_TABLE
        self.events: list[tuple[str, dict[str, Any]]] = []
        # The graph tables read that hold none of the namespaces.
        self.empty_reads: list[str] = []
        # The reads of the wait over every namespace of the org, kept apart.
        self.org_waits: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if sql == steps.USER_NAMESPACES:
            return [{"namespace": ns} for ns in self.user]
        if sql == steps.STAGING_USER_NAMESPACES:
            return [{"namespace": ns} for ns in self.staged]
        if sql == S.pending_drops:
            return [{"namespace": ns} for ns in self.pending]
        assert sql.startswith("SELECT _partition_id AS partition_id"), sql
        staging = steps.CHUNK_STAGING in sql
        (table,) = [t for t in steps._DROPS if f"FROM {t} " in sql]
        if not staging and table != self.placed:
            self.empty_reads.append(table)
            return []
        self.events.append(("staging_partitions" if staging else "partitions", dict(params)))
        scope = params["ns"] if isinstance(params["ns"], list) else [params["ns"]]
        held = [ns for ns in scope if ns in self.staged] if staging else scope
        return [{"partition_id": f"{i:032x}", "n": 2} for i, _ in enumerate(held)]

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        if sql == S.fill_wait:
            self.events.append(("wait_read", dict(params or {})))
            return {"wait_ms": self.wait_ms}
        if sql == S.fill_wait_org:
            self.org_waits.append(dict(params or {}))
            return {"wait_ms": self.org_wait_ms}
        assert sql.startswith("SELECT count() AS n FROM loom.chunk_vector_state WHERE "), sql
        return {"n": self.state}

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        kind = {
            S.write_reset: "reset",
            steps._DROPS[self.placed] + steps.EVERY_REPLICA: "drop",
            steps.STAGING_DROP_PARTITION + steps.EVERY_REPLICA: "staging_drop",
        }[sql]
        self.events.append((kind, dict(params or {})))

    def order(self) -> list[str]:
        return [kind for kind, _ in self.events]


@pytest.fixture
def saga(monkeypatch: pytest.MonkeyPatch):
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    def install(ch: _SagaCH) -> tuple[_SagaCH, list[float], Any]:
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        return ch, slept, sleep

    return install


async def test_the_user_scope_writes_a_reset_before_and_after_the_drop(saga: Any) -> None:
    """Each namespace that holds the user gets a reset that marks its drop as to come,
    then the drop of its partitions, then a reset that marks it done: a build that
    overlapped the drop names an older request than the newest. A search that read
    the state before the first reset reads the index for a cache period and a
    candidate read more, so the drop waits that long after it: the other users'
    chunks of the namespace are not missing from such a search."""
    ch, slept, _ = saga(_SagaCH(user=["alices", "shared"]))

    async def sleep(seconds: float) -> None:
        ch.events.append(("sleep", {"seconds": seconds}))

    dropped = await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep)

    assert dropped == 4
    assert ch.order() == [
        "reset",
        "sleep",
        "staging_partitions",
        "partitions",
        "drop",
        "drop",
        "reset",
    ]
    assert ch.events.pop(1)[1] == {"seconds": vi.SEARCH_HOLD_SECONDS}
    first, last = ch.events[0][1], ch.events[-1][1]
    assert first == {
        "org": "o",
        "ns": ["alices", "shared"],
        "detail": '{"drop": "pending", "reason": "erasure"}',
        "actor": "process:erasure",
    }
    assert last == {**first, "detail": '{"drop": "done", "reason": "erasure"}'}
    assert ch.events[1][1] == {"org": "o", "ns": ["alices", "shared"]}
    assert slept == []  # no build row: no fill to wait for


async def test_a_namespace_whose_build_holds_the_user_drops_its_staging_rows_first(
    saga: Any,
) -> None:
    """A build fills the staging table before it moves the parts into the index table:
    a namespace that holds the user's vectors only there is erased too, its staging
    partitions dropped before its index partitions, so a swap between the two moves
    nothing the second drop leaves."""
    ch, _, sleep = saga(_SagaCH(staged=["building"]))

    dropped = await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep)

    assert dropped == 4
    assert ch.order() == [
        "reset",
        "staging_partitions",
        "staging_drop",
        "partitions",
        "drop",
        "reset",
    ]
    assert ch.events[0][1]["ns"] == ["building"]


async def test_a_namespace_placed_in_another_graph_table_is_dropped_there(saga: Any) -> None:
    """A namespace whose index was placed in another graph table is found and dropped
    there, and every other graph table is read for it."""
    ch, _, sleep = saga(_SagaCH(user=["shared"]))
    ch.placed = "loom.chunk_vectors_4"

    assert await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep) == 2

    assert ch.order() == ["reset", "staging_partitions", "partitions", "drop", "reset"]
    assert ch.empty_reads == ["loom.chunk_vectors", "loom.chunk_vectors_2", "loom.chunk_vectors_3"]


async def test_a_user_with_no_vector_and_no_pending_drop_writes_nothing(saga: Any) -> None:
    ch, slept, sleep = saga(_SagaCH())
    assert await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep) == 0
    assert ch.events == [] and slept == []


async def test_the_user_scope_waits_out_every_fill_of_the_org_before_it_reads_the_namespaces(
    saga: Any,
) -> None:
    """A fill statement that started 30 s ago in a namespace whose index holds no row
    of the user yet may have read the user's chunks before the erasure stamped them.
    The step waits out the statement's time limit before it reads which namespaces
    hold the user, so the namespace the statement filled meanwhile is dropped too."""
    ch, slept, _ = saga(_SagaCH(org_wait_ms=90_000))

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        ch.user = ["filling"]  # the statement commits the user's vectors meanwhile

    assert await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep) == 2

    assert slept == [90.0, vi.SEARCH_HOLD_SECONDS] and ch.org_waits == [{"org": "o"}]
    assert ch.order() == ["reset", "staging_partitions", "partitions", "drop", "reset"]
    assert ch.events[0][1]["ns"] == ["filling"]
    assert S.fill_wait_org == S.fill_wait.replace(" AND namespace IN {ns:Array(String)}", "")


async def test_a_resumed_user_step_writes_the_second_reset(saga: Any) -> None:
    """A saga that stopped after its drop finds no row of the user; the namespaces
    whose first reset still says the drop is to come get the drop and the second
    reset all the same."""
    ch, slept, sleep = saga(_SagaCH(pending=["shared"]))
    await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep)
    assert ch.order() == ["reset", "staging_partitions", "partitions", "drop", "reset"]
    assert ch.events[-1][1]["ns"] == ["shared"]
    assert ch.events[-1][1]["detail"] == '{"drop": "done", "reason": "erasure"}'


async def test_the_step_waits_out_a_recent_fill(saga: Any) -> None:
    """A fill statement that read a chunk before the erasure reached it may still
    commit: the drop waits what is left of the statement's time limit. The user scope
    waits for a fill once, on the fill starts of the org, before its first reset: a
    fill statement of one of its namespaces that is still running then began after
    the erasure reached `chunks`, so the step does not wait for it, and its other
    sleep is the searches'. The namespace scope waits on its namespaces' fill
    starts."""
    ch, slept, sleep = saga(_SagaCH(user=["shared"], org_wait_ms=37_250, wait_ms=120_000))
    await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep)
    assert slept == [37.25, vi.SEARCH_HOLD_SECONDS]
    assert ch.order() == ["reset", "staging_partitions", "partitions", "drop", "reset"]

    ch, slept, sleep = saga(_SagaCH(wait_ms=120_000))
    del slept[:]
    await saga_steps._step_drop_chunk_vectors_by_ns("o", ["team", "acl-team"], sleep=sleep)
    assert slept == [120.0]
    assert ch.order() == ["wait_read", "staging_partitions", "partitions", "drop", "drop"]
    assert ch.events[0][1] == {"org": "o", "ns": ["team", "acl-team"]}

    # no build filled inside the limit: the step does not sleep at all
    ch, slept, sleep = saga(_SagaCH(wait_ms=0))
    del slept[:]
    await saga_steps._step_drop_chunk_vectors_by_ns("o", "team", sleep=sleep)
    assert slept == []


async def test_the_steps_longest_sleep_is_inside_the_recovery_pass(saga: Any) -> None:
    """The recovery worker runs a resumed saga inside its pass, and starts a second
    copy of a saga whose step is older than its stale threshold. The step sleeps one
    fill time limit at most, and in the user scope the time a search may still read
    the index, which together are inside both."""
    limit_ms = vi.FILL_TIME_LIMIT_SECONDS * 1000
    ch, slept, sleep = saga(_SagaCH(user=["shared"], org_wait_ms=limit_ms, wait_ms=limit_ms))
    await saga_steps._step_drop_chunk_vectors_by_user("o", "alice", sleep=sleep)
    of_user = [vi.FILL_TIME_LIMIT_SECONDS, vi.SEARCH_HOLD_SECONDS]
    assert slept == of_user
    await saga_steps._step_drop_chunk_vectors_by_ns("o", "team", sleep=sleep)
    assert slept[2:] == [vi.FILL_TIME_LIMIT_SECONDS]  # one sleep
    assert sum(of_user) < registry.pass_deadline_seconds("erasure_recovery")
    assert sum(of_user) < RecoveryConfig().stale_threshold_seconds


async def test_the_namespace_scope_deletes_the_state_rows(
    saga: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the drop, the namespace's method, reset and build rows leave with a
    lightweight delete under the scope's own predicate; no reset is written for a
    namespace that is going."""
    deleted: list[tuple[str, str, dict[str, Any]]] = []

    async def lightweight(table: str, *, where: str, params: dict[str, Any], ch: Any) -> None:
        deleted.append((table, where, params))

    monkeypatch.setattr(erasure_mutations, "run_lightweight_delete", lightweight)
    ch, slept, sleep = saga(_SagaCH(state=3))

    assert await saga_steps._step_drop_chunk_vectors_by_ns("o", "team", sleep=sleep) == 2
    assert ch.order() == ["wait_read", "staging_partitions", "partitions", "drop"]
    assert deleted == [
        (
            "loom.chunk_vector_state",
            "org = {org:String} AND namespace = {ns:String}",
            {"org": "o", "ns": "team"},
        )
    ]

    # a namespace and its mirrors: one delete over the list
    del deleted[:]
    await saga_steps._step_drop_chunk_vectors_by_ns("o", ["team", "acl-team"], sleep=sleep)
    assert deleted == [
        (
            "loom.chunk_vector_state",
            "org = {org:String} AND namespace IN {ns:Array(String)}",
            {"org": "o", "ns": ["team", "acl-team"]},
        )
    ]

    # no state row: no delete is issued, so a step that runs again costs one count
    del deleted[:]
    ch, slept, sleep = saga(_SagaCH(state=0))
    await saga_steps._step_drop_chunk_vectors_by_ns("o", "team", sleep=sleep)
    assert deleted == []


# ---------------------------------------------------------------------------
# The copy rows: each namespace re-centred or cleared under its clusters lease
# ---------------------------------------------------------------------------


@pytest.fixture
def copy_step(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Records the copy step's waits, leases, centroid deletes, state writes, deletes and
    reads of the org's build states; `kb` is the org's one namespace whose method is `ivf`,
    and both `kb` and `plain` hold copy rows of the user, of model `m`. Every namespace's
    copy back-fill batches are waited out first (`copy wait`), and the fills of the copies
    of their derived shadows on their targets' rows (`shadow wait`). No state row names a
    generation, and each namespace holds one, so every generation delete is sent."""
    events: list[tuple[Any, ...]] = []
    states = [
        vi.index_state({"org": "o", "namespace": "kb", "method": vi.IVF}),
        vi.index_state({"org": "o", "namespace": "plain", "method": vi.HNSW}),
    ]

    async def org_build_states(spec: Any, org: str, *, ch: Any = None) -> list[vi.IndexState]:
        events.append(("states", org))
        return states

    async def request_reset(spec: Any, org: str, namespaces: Any, reason: str, **kw: Any) -> None:
        events.append(("reset", tuple(namespaces), reason, kw["drop"]))

    async def wait_out(spec: Any, org: str, namespaces: Any, sleep: Any) -> None:
        events.append(("wait", None if namespaces is None else tuple(namespaces)))

    async def erased_namespaces(org: str, *, where: str, params: Any, **_: Any) -> list[Any]:
        events.append(("erased", where, tuple(sorted(params))))
        return [("kb", "m"), ("plain", "m")]

    async def deleted(*args: Any, **_: Any) -> int:
        events.append(("delete", *args))
        return 3

    async def copy_fill_wait(wait: Any, org: str, namespaces: Any, **_: Any) -> float:
        kind = {
            saga_steps.memory_steps.COPY_FILL: "copy wait",
            saga_steps.memory_steps.SHADOW_COPY_FILL: "shadow wait",
        }[wait]
        events.append((kind, None if namespaces is None else tuple(namespaces)))
        return 0.0

    async def read_slots(spec: Any, slots: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    async def write_slot(spec: Any, org: str, ns: str, slot: str, value: str, **_: Any) -> None:
        events.append(("slot", ns, slot, value))

    async def delete_centroids(org: str, namespaces: Any) -> None:
        # A centroid belongs to no document: no hold's filter narrows its delete.
        assert erasure_mutations.current_doc_filter() is None
        events.append(("centroids", org, tuple(namespaces)))

    async def delete_other_generations(org: str, ns: str, cls: str, scope: str, **kw: Any) -> None:
        events.append(("generations", ns, kw["generation"]))

    async def generation_span(org: str, ns: str, cls: str, scope: str) -> tuple[int, int]:
        return 2, 2

    async def with_documents_of(org: str, user_id: str, namespaces: Any) -> list[str]:
        events.append(("documents of", user_id, tuple(namespaces)))
        return [ns for ns in namespaces if ns != "idle"]

    async def read_generation(*_: Any, **__: Any) -> None:
        return None  # no cluster to re-centre: test_erasure_ivf_recentre.py re-centres

    @asynccontextmanager
    async def clusters_lease(org: str, ns: str, *, wait_s: float = 0.0):
        assert wait_s == vector_ivf_maintenance.ERASURE_WAIT_SECONDS
        events.append(("lease", ns))
        yield True

    monkeypatch.setattr(index_state, "slot_fill_wait_seconds", copy_fill_wait)
    monkeypatch.setattr(index_state, "read_slots", read_slots)
    monkeypatch.setattr(index_state, "write_slot", write_slot)
    monkeypatch.setattr(saga_steps.memory_steps, "delete_document_centroids", delete_centroids)
    monkeypatch.setattr(index_state, "org_build_states", org_build_states)
    monkeypatch.setattr(index_state, "request_reset", request_reset)
    monkeypatch.setattr(saga_steps, "wait_out_fill", wait_out)
    monkeypatch.setattr(saga_steps.memory_steps, "delete_chunk_ivf", deleted)
    monkeypatch.setattr(saga_steps.memory_steps, "delete_chunk_ivf_by_namespace", deleted)
    monkeypatch.setattr(copy_repo, "erased_namespaces", erased_namespaces)
    monkeypatch.setattr(vector_centroids, "delete_other_generations", delete_other_generations)
    monkeypatch.setattr(vector_centroids, "generation_span", generation_span)
    monkeypatch.setattr(saga_steps.memory_steps, "with_documents_of", with_documents_of)
    monkeypatch.setattr(vector_centroids, "read_generation", read_generation)
    monkeypatch.setattr(vector_ivf_maintenance, "clusters_lease", clusters_lease)
    return events


async def test_a_namespace_erasure_clears_each_namespace_under_its_clusters_lease(
    copy_step: list[tuple[Any, ...]],
) -> None:
    """With no legal hold, each namespace's copy rows go under its lease with every
    centroid and its `generation` and `maintenance` rows, after every fill of the copy
    back-fill and of the index builds that may still commit. No build is reset."""
    gen, upkeep = methods.GENERATION_SLOT, methods.MAINTENANCE_SLOT
    assert await saga_steps._step_delete_chunk_ivf_by_ns("o", ["plain", "kb"]) == 6
    assert copy_step == [
        ("copy wait", ("plain", "kb")),
        ("shadow wait", ()),
        ("wait", ("plain", "kb")),
        *(
            event
            for ns in ("kb", "plain")
            for event in (
                ("lease", ns),
                ("delete", "o", ns),
                ("generations", ns, 0),
                ("slot", ns, gen, ""),
                ("slot", ns, upkeep, ""),
            )
        ),
    ]


async def test_a_namespace_erasure_waits_out_the_fill_of_each_shadows_copy(
    copy_step: list[tuple[Any, ...]],
) -> None:
    """A derived shadow's copy fill records each statement's start on its target's row, so
    the wait for a scope that names a shadow reads its target's; the longer wait holds."""
    waits = {
        saga_steps.memory_steps.COPY_FILL: 1.5,
        saga_steps.memory_steps.SHADOW_COPY_FILL: 4.0,
    }
    slept: list[float] = []

    async def fill_wait(wait: Any, org: str, namespaces: Any, **_: Any) -> float:
        copy_step.append((wait.slot, tuple(namespaces)))
        return waits[wait]

    async def sleep(s: float) -> None:
        slept.append(s)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(saga_steps.index_state, "slot_fill_wait_seconds", fill_wait)
        await saga_steps.wait_out_copy_fill("o", ["kb", "kb~derived", "plain"], sleep)
    assert copy_step == [
        (methods.COPY_SLOT, ("kb", "kb~derived", "plain")),
        (methods.SHADOW_COPY_SLOT, ("kb",)),
    ]
    assert slept == [4.0]


async def test_a_held_namespace_erasure_recentres_before_it_deletes(
    copy_step: list[tuple[Any, ...]],
) -> None:
    """Under a legal hold the documents it erases go a namespace and model at a time,
    under the lease, after every generation but the serving one; the rows read and
    deleted both take the hold's filter."""
    held = DocFilter(mode="exclude", doc_keys=((11, 12),), namespaces=("legal",))
    with erasure_mutations.doc_filter_scope(held):
        assert await saga_steps._step_delete_chunk_ivf_by_ns("o", ["kb", "plain"]) == 6
    scope = saga_steps.memory_steps.chunk_ivf_of_namespaces(["kb", "plain"])
    [erased] = [e for e in copy_step if e[0] == "erased"]
    assert erased[1].startswith(f"{scope.where} AND ")
    assert "erased_ns" in erased[2] and len(erased[2]) > 1
    assert [e for e in copy_step if e[0] in ("lease", "generations", "delete")] == [
        ("lease", "kb"),
        ("generations", "kb", 0),
        ("delete", "o", "kb", "m", scope),
        ("lease", "plain"),
        ("generations", "plain", 0),
        ("delete", "o", "plain", "m", scope),
    ]


async def test_a_held_namespace_erasure_takes_the_recorded_clusters_of_its_namespaces_alone(
    copy_step: list[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge recorded a cluster in `kb` and one in `elsewhere`. The erasure of `kb` and
    `plain` under a legal hold re-centres the recorded cluster of `kb` beside the rows it
    erases, and leaves `elsewhere`, whose lease it does not wait for; a user erasure,
    whose purged versions may be in any namespace, takes `elsewhere` too."""
    recorded = {"seq": 1, "clusters": [[1, 1]]}

    async def read_slots(spec: Any, slots: Any, *, namespace: Any = None, **_: Any) -> list[Any]:
        return [
            {"org": "o", "namespace": ns, "slot": slot, "value": "1", "detail": recorded}
            for ns in ("elsewhere", "kb")
            for slot in slots
            if slot == methods.RECENTRE_SLOT and namespace in (None, ns)
        ]

    @asynccontextmanager
    async def recentre_lease(org: str, ns: str):
        yield True

    monkeypatch.setattr(index_state, "read_slots", read_slots)
    monkeypatch.setattr(vector_recentre, "lease", recentre_lease)
    held = DocFilter(mode="exclude", doc_keys=((11, 12),), namespaces=("legal",))
    with erasure_mutations.doc_filter_scope(held):
        await saga_steps._step_delete_chunk_ivf_by_ns("o", ["kb", "plain"])
    assert [e[1] for e in copy_step if e[0] == "lease"] == ["kb", "plain"]

    del copy_step[:]
    await saga_steps._step_delete_chunk_ivf_by_user("o", "alice")
    assert [e[1] for e in copy_step if e[0] == "lease"] == ["elsewhere", "kb", "plain"]


async def test_the_users_copy_rows_wait_out_every_fill_of_the_org_first(
    copy_step: list[tuple[Any, ...]],
) -> None:
    """With no centroid to delete, the org's build states are read once."""
    assert await saga_steps._step_delete_chunk_ivf_by_user("o", "alice") == 6
    alices = saga_steps.memory_steps.chunk_ivf_of_user("alice")
    assert copy_step == [
        ("wait", None),
        ("copy wait", None),
        ("shadow wait", None),
        ("erased", UID, ("uid",)),
        ("states", "o"),
        ("documents of", "alice", ()),
        ("lease", "kb"),
        ("generations", "kb", 0),
        ("delete", "o", "kb", "m", alices),
        ("lease", "plain"),
        ("generations", "plain", 0),
        ("delete", "o", "plain", "m", alices),
    ]
    assert dict(saga_steps.NAMESPACE_STEPS)["vector_centroids.delete"] is (
        saga_steps.memory_steps.delete_vector_centroids_by_namespace
    )


async def test_a_build_under_way_loses_its_generation_to_a_user_erasure(
    copy_step: list[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A training under way may have sampled the user's vectors from the chunks: the
    generations but the serving one of a namespace whose `ivf` build is under way and
    where the user wrote a document go, though it holds no copy row of the user. `idle`,
    whose build is under way too, holds no document of the user and keeps its build's
    generation."""

    async def org_build_states(spec: Any, org: str, *, ch: Any = None) -> list[vi.IndexState]:
        return [
            vi.index_state({"org": org, "namespace": "kb", "method": vi.IVF}),
            vi.index_state(
                {"org": org, "namespace": "growing", "method": vi.IVF, "build": vi.CLUSTERING}
            ),
            vi.index_state(
                {"org": org, "namespace": "idle", "method": vi.IVF, "build": vi.VERIFYING}
            ),
        ]

    monkeypatch.setattr(index_state, "org_build_states", org_build_states)
    await saga_steps._step_delete_chunk_ivf_by_user("o", "alice")
    assert ("documents of", "alice", ("growing", "idle")) in copy_step
    assert [e for e in copy_step if e[0] in ("lease", "generations")] == [
        ("lease", "growing"),
        ("generations", "growing", 0),
        ("lease", "kb"),
        ("generations", "kb", 0),
        ("lease", "plain"),
        ("generations", "plain", 0),
    ]


async def test_every_cluster_moves_where_the_erased_user_wrote_a_document(
    copy_step: list[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy's retention TTL takes rows with no record, so a centroid may hold a
    vector of the user's that no copy row holds: the user step has every cluster moved
    in each namespace that serves a generation and holds a document of the user (`idle`
    holds none), beside the build under way where the user wrote one; a namespace
    erasure under a legal hold, in each of its namespaces. Each names its saga, so a
    run of the step goes on from the clusters an earlier run of it moved."""

    async def org_build_states(spec: Any, org: str, *, ch: Any = None) -> list[vi.IndexState]:
        return [
            vi.index_state(
                {"org": org, "namespace": "growing", "method": vi.IVF, "build": vi.CLUSTERING}
            )
        ]

    served = {"kb": "2:b2", "served": "3:a1", "idle": "4:c3", "plain": ""}

    async def read_slots(spec: Any, slots: Any, **_: Any) -> list[dict[str, Any]]:
        return [
            {"org": "o", "namespace": ns, "slot": slot, "value": value, "detail": {}}
            for ns, value in served.items()
            for slot in slots
            if slot == methods.GENERATION_SLOT
        ]

    asked: list[dict[str, Any]] = []

    async def recentre_and_delete(org: str, erased: Any, delete: Any, **kw: Any) -> int:
        asked.append(kw)
        return 0

    monkeypatch.setattr(index_state, "org_build_states", org_build_states)
    monkeypatch.setattr(index_state, "read_slots", read_slots)
    monkeypatch.setattr(vector_ivf_maintenance, "recentre_and_delete", recentre_and_delete)

    with erasure_mutations.saga_scope("e1"):
        await saga_steps._step_delete_chunk_ivf_by_user("o", "alice")
    assert ("documents of", "alice", ("growing", "idle", "kb", "served")) in copy_step
    [user] = asked
    assert (user["building"], user["whole"]) == (["growing"], ["kb", "served"])
    assert user["erasure"] == "e1"

    held = DocFilter(mode="exclude", doc_keys=((11, 12),), namespaces=("legal",))
    with erasure_mutations.saga_scope("e2"), erasure_mutations.doc_filter_scope(held):
        await saga_steps._step_delete_chunk_ivf_by_ns("o", ["kb", "plain"])
    assert asked[1]["whole"] == asked[1]["namespaces"] == ["kb", "plain"]
    assert asked[1]["erasure"] == "e2"


async def test_a_user_erasure_fails_with_nothing_deleted_while_the_lease_is_held(
    copy_step: list[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A split or a build holds the lease past the wait: the step fails, to be run
    again, with no row of that namespace deleted."""

    @asynccontextmanager
    async def busy(org: str, ns: str, *, wait_s: float = 0.0):
        copy_step.append(("lease", ns))
        yield False

    monkeypatch.setattr(vector_ivf_maintenance, "clusters_lease", busy)
    with pytest.raises(leases.LeaseBusy):
        await saga_steps._step_delete_chunk_ivf_by_user("o", "alice")
    assert [e for e in copy_step if e[0] in ("generations", "delete")] == []


async def test_the_clusters_the_backfill_trained_go_before_the_users_copy_rows(
    copy_step: list[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`plain` is copied by centroids an earlier build's copy back-fill trained on a
    sample of its chunks, which may hold the user's vectors, and no read serves yet: its
    centroids are
    deleted, then its copy's row loses the generation, before the copy rows go; its
    `generation` row, which names none, is not written. The org's build states are read
    again after that delete. `served` serves its generation, which the erasure re-centres
    instead, and `kb` is its `ivf` build's."""
    copy_slot = saga_steps.vector_copy_state.COPY_SLOT
    generation_slot = saga_steps.vector_copy_state.GENERATION_SLOT
    rows = [
        ("plain", copy_slot, vi.BACKFILLING, {"model": "m", "generation": 4, "band": 16}),
        ("served", copy_slot, vi.READY, {"model": "m", "generation": 3}),
        ("served", generation_slot, "3:a1", {}),
        ("kb", copy_slot, vi.READY, {"model": "m", "generation": 2}),
        ("kb", generation_slot, "2:b2", {}),
    ]

    async def user_namespaces(org: str, user_id: str) -> list[str]:
        return ["kb", "plain", "served"]

    async def read_slots(spec: Any, slots: Any, *, org: Any = None, **_: Any) -> list[Any]:
        return [
            {"org": "o", "namespace": ns, "slot": slot, "value": value, "detail": detail}
            for ns, slot, value, detail in rows
            if slot in slots
        ]

    async def erased_namespaces(org: str, **_: Any) -> list[Any]:
        copy_step.append(("erased",))
        return [(ns, "m") for ns in await user_namespaces(org, "alice")]

    monkeypatch.setattr(copy_repo, "erased_namespaces", erased_namespaces)
    monkeypatch.setattr(index_state, "read_slots", read_slots)

    await saga_steps._step_delete_chunk_ivf_by_user("o", "alice")
    # the namespaces holding the user's rows are read once, for both
    assert copy_step[:8] == [
        ("wait", None),
        ("copy wait", None),
        ("shadow wait", None),
        ("erased",),
        ("states", "o"),
        ("centroids", "o", ("plain",)),
        ("slot", "plain", copy_slot, vi.BACKFILLING),
        ("states", "o"),
    ]
    assert ("slot", "plain", generation_slot, "") not in copy_step
    assert [e for e in copy_step if e[0] == "erased"] == [("erased",)]
    # the serving generation stays, and every other one goes
    assert ("generations", "served", 3) in copy_step
