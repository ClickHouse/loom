"""The erasure step of loom.chunk_vectors on a real ClickHouse, through the server's
client: a scope's partitions are found by their ids and dropped, a neighbour's stay,
and the residue census counts what is left.

A defect these fail on: a drop that reaches another namespace or org, a partition
addressed by a name instead of its id, a user erasure that leaves a namespace holding
the user's vectors, and a drop ClickHouse refuses above its size limit.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.core.ch import get_client
from server.core.ch_errors import error_code
from server.erasure.store import census
from server.erasure.store import steps_chunk_vectors as steps
from tests.integration._chunk_vectors import COUNT_BY_NAMESPACE_AND_USER, INSERT_VECTORS, vectors
from tests.integration._resources import unique_org

TABLE_OR_PARTITION_SIZE_EXCEEDS_MAX_DROP_SIZE_LIMIT = 359


@pytest.fixture(autouse=True)
async def _ch_connected():
    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


async def _fill(org: str, namespace: str, user_id: str, n: int, model: str = "m") -> None:
    await get_client().execute(INSERT_VECTORS, vectors(org, namespace, user_id, n, model))


async def _held(org: str) -> dict[tuple[str, str], int]:
    rows = await get_client().query_all(COUNT_BY_NAMESPACE_AND_USER, {"org": org})
    return {(str(r["namespace"]), str(r["user_id"])): int(r["n"]) for r in rows}


async def _partitions(org: str) -> dict[tuple[str, str], str]:
    rows = await get_client().query_all(
        "SELECT namespace, embedding_model, any(_partition_id) AS id, uniqExact(_partition_id) AS n "
        "FROM loom.chunk_vectors WHERE org = {org:String} GROUP BY namespace, embedding_model",
        {"org": org},
    )
    assert all(int(r["n"]) == 1 for r in rows)  # one partition per (org, namespace, model)
    return {(str(r["namespace"]), str(r["embedding_model"])): str(r["id"]) for r in rows}


async def test_a_namespace_erasure_drops_its_partitions_and_no_other() -> None:
    org, other_org = unique_org("idx-ns"), unique_org("idx-ns-other")
    await _fill(org, "team", "alice", 3)
    await _fill(org, "team", "bob", 2, model="m2")  # a second model: a second partition
    await _fill(org, "kept", "alice", 4)
    await _fill(other_org, "team", "alice", 1)  # the same namespace name in another org
    before = await census.table_residue(org, "namespace", "team")
    assert before["loom.chunk_vectors"] == 5

    assert await steps.drop_partitions_by_namespace(org, "team") == 5

    assert await _held(org) == {("kept", "alice"): 4}
    assert await _held(other_org) == {("team", "alice"): 1}
    after = await census.table_residue(org, "namespace", "team")
    assert after["loom.chunk_vectors"] == 0
    kept = await census.table_residue(org, "namespace", "kept")
    assert kept["loom.chunk_vectors"] == 4
    # run again, as a resumed saga does: nothing in scope, nothing dropped
    assert await steps.drop_partitions_by_namespace(org, "team") == 0
    assert await _held(org) == {("kept", "alice"): 4}


async def test_a_namespace_list_erasure_drops_each_listed_namespace() -> None:
    org = unique_org("idx-list")
    for namespace in ("a", "b", "kept"):
        await _fill(org, namespace, "-", 2)
    assert await steps.drop_partitions_by_namespace(org, ["a", "b"]) == 4
    assert await _held(org) == {("kept", "-"): 2}
    listed = await census.table_residue(org, "namespace", ["a", "b"])
    assert listed["loom.chunk_vectors"] == 0


async def test_a_user_erasure_drops_every_namespace_that_holds_the_user() -> None:
    """The whole index of a namespace that holds a row of the user leaves, another
    user's rows of it included; a namespace without the user keeps its index."""
    org, other_org = unique_org("idx-user"), unique_org("idx-user-other")
    await _fill(org, "shared", "alice", 3)
    await _fill(org, "shared", "bob", 2)
    await _fill(org, "alices", "alice", 1)
    await _fill(org, "bobs", "bob", 4)
    await _fill(other_org, "shared", "alice", 1)  # the same user id in another org

    assert await steps.drop_partitions_by_user(org, "alice") == 6

    assert await _held(org) == {("bobs", "bob"): 4}
    assert await _held(other_org) == {("shared", "alice"): 1}
    assert await steps.drop_partitions_by_user(org, "alice") == 0


async def test_a_partition_id_is_a_hash_whatever_the_names_hold() -> None:
    """Quotes, slashes, a backslash and other scripts in an org or namespace name never
    reach a statement: the partition is found under the bound predicate and addressed by
    an id that is a hash of the tuple."""
    tail = unique_org("idx-odd").removeprefix("it-idx-odd-")
    org = f"o'rg\"/../\\{tail}-é漢字 ;--"
    odd = 'n\'s "quoted"/../\\x-é漢字 ; DROP TABLE loom.chunks --'
    near = odd.replace("'", "")  # differs by one quote
    try:
        await _fill(org, odd, "u'ser", 2)
        await _fill(org, near, "u'ser", 3)
        ids = await _partitions(org)
        assert set(ids) == {(odd, "m"), (near, "m")}
        assert all(re.fullmatch(r"[0-9a-f]{32}", pid) for pid in ids.values()), ids
        assert len(set(ids.values())) == 2

        assert await steps.drop_partitions_by_namespace(org, odd) == 2
        assert await _held(org) == {(near, "u'ser"): 3}
    finally:
        # The org is not one the session purge knows: its own step removes what is left.
        await steps.drop_partitions_by_namespace(org, [odd, near])
    assert await _held(org) == {}


class _OneByteLimit:
    """The server's client with a partition drop limit of one byte on every statement
    it sends, as a server configured with `max_partition_size_to_drop = 1` applies it."""

    limit = {"max_partition_size_to_drop": 1}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return await get_client().query_all(sql, params)

    async def execute(self, sql: str, params: Any = None) -> None:
        await get_client().execute(sql, params, settings=self.limit)


async def test_the_drop_passes_a_one_byte_partition_size_limit() -> None:
    """Under a one-byte limit ClickHouse refuses a plain drop of the partition; the
    step's statement lifts the limit for itself and the erasure needs no operator."""
    org = unique_org("idx-limit")
    await _fill(org, "big", "alice", 8)
    ((_, partition_id),) = (await _partitions(org)).items()
    with pytest.raises(Exception) as refused:  # the driver's error, told by its code
        await get_client().execute(
            "ALTER TABLE loom.chunk_vectors DROP PARTITION ID {partition_id:String}",
            {"partition_id": partition_id},
            settings=_OneByteLimit.limit,
        )
    assert error_code(refused.value) == TABLE_OR_PARTITION_SIZE_EXCEEDS_MAX_DROP_SIZE_LIMIT
    assert await _held(org) == {("big", "alice"): 8}

    assert await steps.drop_partitions_by_namespace(org, "big", ch=_OneByteLimit()) == 8
    assert await _held(org) == {}
