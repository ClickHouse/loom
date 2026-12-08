"""The erasure step of loom.chunk_vectors, through a stub client.

A defect these fail on: a drop ClickHouse refuses above its size limit, a caller's
value rendered into the statement, a user erasure that leaves a namespace holding the
user's vectors, a row deleted one by one (which stops the graph of its part), or an
`ALTER` issued against an empty table. CH-free; the statements run on a real
ClickHouse in tests/integration/test_erasure_chunk_vectors.py.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.erasure.app import saga_steps
from server.erasure.store import census as erasure_census
from server.erasure.store import steps_chunk_vectors as steps
from server.erasure.store.predicates import UID


class _StubCH:
    """Answers the partition read with `partitions`; records every statement."""

    def __init__(self, partitions: list[tuple[str, int]]) -> None:
        self.partitions = partitions
        self.reads: list[tuple[str, dict[str, Any]]] = []
        self.executed: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.reads.append((sql, params or {}))
        return [{"partition_id": pid, "n": n} for pid, n in self.partitions]

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params or {}))


_A, _B = "043f26609d5709f21cfcebdd4a4c0d07", "c710c13928c84fa5333df81d2afde458"


def test_the_drop_carries_the_size_limit_setting() -> None:
    """ClickHouse refuses a partition drop above `max_partition_size_to_drop` unless the
    statement lifts the limit; the id is bound, never rendered."""
    ch = _StubCH([(_A, 3)])
    n = asyncio.run(steps.drop_partitions_by_namespace("o", "ns", ch=ch))
    assert n == 3
    assert ch.executed == [
        (
            "ALTER TABLE loom.chunk_vectors DROP PARTITION ID {partition_id:String} "
            "SETTINGS max_partition_size_to_drop = 0",
            {"partition_id": _A},
        )
    ]
    # nothing of the scope is in the statement text
    assert "ns" not in ch.executed[0][0].split() and "'" not in ch.executed[0][0]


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


def test_the_user_scope_drops_each_namespace_that_holds_the_user() -> None:
    """The read names every partition of each namespace of the org that holds a row of
    the user, so the whole namespace's index leaves, not only the user's rows."""
    ch = _StubCH([(_A, 5), (_B, 7)])
    assert asyncio.run(steps.drop_partitions_by_user("o", "alice", ch=ch)) == 12
    ((sql, params),) = ch.reads
    assert sql == (
        "SELECT _partition_id AS partition_id, count() AS n FROM loom.chunk_vectors "
        "WHERE org = {org:String} AND namespace IN (SELECT namespace FROM loom.chunk_vectors "
        "WHERE org = {org:String} AND user_id = {uid:String}) "
        "GROUP BY _partition_id ORDER BY _partition_id"
    )
    assert params == {"org": "o", "uid": "alice"}
    assert [p["partition_id"] for _, p in ch.executed] == [_A, _B]
    assert all(s == steps.DROP_PARTITION for s, _ in ch.executed)


def test_an_empty_table_issues_no_alter() -> None:
    for run in (
        steps.drop_partitions_by_namespace("o", "ns", ch=_StubCH([])),
        steps.drop_partitions_by_namespace("o", ["a", "b"], ch=_StubCH([])),
        steps.drop_partitions_by_user("o", "alice", ch=_StubCH([])),
    ):
        assert asyncio.run(run) == 0
    ch = _StubCH([])
    asyncio.run(steps.drop_partitions_by_user("o", "alice", ch=ch))
    assert len(ch.reads) == 1 and ch.executed == []


def test_no_row_of_the_table_is_deleted_one_by_one() -> None:
    """A deleted row stops ClickHouse searching the graph of its part: the module holds
    no row delete, lightweight or by mutation."""
    import inspect

    source = inspect.getsource(steps)
    assert "DELETE FROM" not in source and " DELETE WHERE" not in source
    assert "loom.chunk_vectors" not in erasure_census.STEP_ONLY_TABLES


def test_the_step_follows_the_chunk_step_in_both_scopes_and_owns_its_census_row() -> None:
    for saga in (saga_steps.USER_STEPS, saga_steps.NAMESPACE_STEPS):
        names = [name for name, _ in saga]
        assert names.index("chunk_vectors.drop") == names.index("chunks.supersede") + 1
    assert dict(saga_steps.USER_STEPS)["chunk_vectors.drop"] is steps.drop_partitions_by_user
    assert (
        dict(saga_steps.NAMESPACE_STEPS)["chunk_vectors.drop"] is steps.drop_partitions_by_namespace
    )
    (row,) = [s for s in erasure_census._CENSUS if s.table == "loom.chunk_vectors"]
    # every row counts, in both scopes, and a plain MergeTree is never read FINAL
    assert (row.live, row.user_pred, row.final) == ("1", UID, False)
    assert (row.ns_step, row.user_step) == ("chunk_vectors.drop", "chunk_vectors.drop")
    for scope in ("namespace", "user_id"):
        assert erasure_census.step_owners(scope)["chunk_vectors.drop"] == ("loom.chunk_vectors",)
        assert erasure_census.steps_to_reopen({"loom.chunk_vectors": 1}, scope) == {
            "chunk_vectors.drop"
        }
