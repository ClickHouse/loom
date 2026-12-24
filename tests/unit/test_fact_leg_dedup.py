"""The fact leg reads each row's head, the version FINAL keeps, through a set of each row
identity's highest version (`fact_sql.head_test_sql`) in place of FINAL."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.memory.app.retrieval import fact_sql, vector_search
from server.memory.domain.search_types import SearchQuery
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, LocalCH, ddl

# The fact read's LIMIT. The gap leg binds it too, under an overlay, which these searches do
# not carry.
_FACT = "{internal_limit:UInt32}"
# The columns of a row's identity, without the alias.
_IDENTITY = {c.strip().removeprefix("e.") for c in fact_sql._ROW_IDENTITY.split(",")}


class _CH:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.calls.append(sql)
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        return None


class _Recorded(LocalCH):
    """What each statement answered, beside the answer."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*EMBEDDINGS, *setup)
        self.answers: list[tuple[str, list[dict[str, Any]]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        self.answers.append((sql, rows))
        return rows


def _q(**kw: Any) -> SearchQuery:
    base: dict[str, Any] = dict(
        org="o",
        namespace="n",
        agent="a",
        scope="private",
        embedding_model="fake",
        query_vec=[0.1] * 4,
        top_k=5,
        search_mode="semantic",
        execution_planes=("fact",),
    )
    base.update(kw)
    return SearchQuery(**base)


def _fact_leg(ch: _CH) -> str:
    legs = [s for s in ch.calls if _FACT in s]
    assert legs, ch.calls
    return legs[0]


@pytest.mark.asyncio
async def test_the_fact_read_names_the_head_set_not_final() -> None:
    ch = _CH()
    await vector_search(_q(), ch=ch)  # type: ignore[arg-type]
    sql = _fact_leg(ch)
    assert "memory_embeddings AS e FINAL" not in sql
    assert sql.count("max(e.version)") == 1
    # grouped by the hash: of two identities with one hash, only the higher head passes
    assert "AS identity_hash, max(e.version)" in sql
    assert "GROUP BY identity_hash)" in sql
    # the set and the read see the same parts
    assert "enable_shared_storage_snapshot_in_query = 1," in sql


def _head_set_prewhere(sql: str) -> str:
    """The PREWHERE of the fact read's head set."""
    start = sql.index("max(e.version)")
    return sql[sql.index("PREWHERE", start) : sql.index("GROUP BY", start)]


_NARROWED: tuple[tuple[dict[str, Any], tuple[str, ...]], ...] = (
    (
        {"user_id": "u", "session_id": "s"},
        (
            "e.agent = {agent:String}",
            "e.user_id = {user_id:String}",
            "e.session_id = {session_id:String}",
        ),
    ),
    ({"session_id": "s"}, ("e.session_id = {session_id:String}",)),
    ({"session_ids": ["s1", "s2"]}, ("e.session_id IN {session_ids:Array(String)}",)),
)


@pytest.mark.asyncio
async def test_a_narrowed_read_builds_the_head_set_of_its_own_rows() -> None:
    """The set tests the read's agent, user, session and model, the same for every version
    of a row, so a read narrowed to them groups its own rows, not the namespace's."""
    for narrowed, tests in _NARROWED:
        ch = _CH()
        await vector_search(_q(**narrowed), ch=ch)  # type: ignore[arg-type]
        head_set = _head_set_prewhere(_fact_leg(ch))
        for test in (*tests, "e.embedding_model = {model:String}"):
            assert test in head_set, (narrowed, test)


@pytest.mark.asyncio
async def test_the_head_set_tests_identity_columns_alone() -> None:
    """A test of a row's state in the set would make an older version the head. The org is
    not in the row identity, so the set's own org test keeps it to one tenant."""
    for narrowed in ({}, *(n for n, _ in _NARROWED)):
        ch = _CH()
        await vector_search(_q(**narrowed), ch=ch)  # type: ignore[arg-type]
        head_set = _head_set_prewhere(_fact_leg(ch))
        assert "e.org = {org:String}" in head_set, narrowed
        columns = set(re.findall(r"\be\.(\w+)", head_set))
        assert columns <= {"org", *_IDENTITY}, (narrowed, columns - {"org", *_IDENTITY})


def test_every_narrowing_test_is_of_an_identity_column() -> None:
    """A read's filter the set took that is not of an identity column (a run, a memory type,
    a tag) would make an older version the head of the rows it leaves in the set."""
    columns = {test.split()[0].removeprefix("e.") for test in fact_sql._NARROWING}
    assert columns <= _IDENTITY, columns - _IDENTITY


def test_the_row_identity_is_the_table_s_sort_key_after_the_org() -> None:
    """The set keeps one version of each identity: a coarser one would drop rows."""
    order_by = ddl("memory_embeddings").split("ORDER BY (", 1)[1].split(")", 1)[0]
    assert order_by == "org, " + fact_sql._ROW_IDENTITY.replace("e.", "")


def _version(
    key: str,
    version: int,
    *,
    text: str = "t",
    tombstoned: bool = False,
    created_at: str = "toDateTime(0)",
) -> str:
    """One version of `key`, in an insert, so a part, of its own; its vector is the query's.
    `created_at` decides its month's partition."""
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
        " embedding_model, embedding_dim, version, valid_at, created_at, last_reinforced_at,"
        " tombstoned_at)"
        f" SELECT 'o', 'n', 'a', '-', '-', '{key}', 'semantic', 'private', '{text}',"
        " arrayWithConstant(3072, toFloat32(0.1)), arrayWithConstant(3072, toFloat32(0.1)),"
        " 'fake', 3072, "
        f"{version}, toDateTime(0), {created_at}, toDateTime(0),"
        f" {'toDateTime(1)' if tombstoned else 'NULL'}"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_search_serves_each_row_s_head_whatever_parts_hold_its_versions() -> None:
    """A revised row serves its newest version alone, whichever month's partition holds the
    older one, a row whose newest version is a tombstone serves nothing, and a version
    written twice is read twice and served once."""
    ch = _Recorded(
        # no merge collapses the versions before the read
        "SYSTEM STOP MERGES loom.memory_embeddings",
        # a month later than the others
        _version("revised", 1, text="old", created_at="toDateTime(2678400)"),
        _version("revised", 2, text="new"),
        _version("deleted", 1),
        _version("deleted", 2, tombstoned=True),
        _version("twice", 1),
        _version("twice", 1),
        _version("kept", 1),
    )

    hits = await vector_search(_q(query_vec=[0.1] * 3072), ch=ch)

    parts = await ch.query_all(
        "SELECT count() AS n, uniqExact(partition) AS months FROM system.parts WHERE active"
    )
    assert parts == [{"n": 7, "months": 2}]
    read = next(rows for sql, rows in ch.answers if _FACT in sql)
    assert sorted((r["memory_key"], r["version"]) for r in read) == [
        ("kept", 1),
        ("revised", 2),
        ("twice", 1),
        ("twice", 1),
    ]
    assert sorted((h.memory_key, h.version, h.content_excerpt) for h in hits) == [
        ("kept", 1, "t"),
        ("revised", 2, "new"),
        ("twice", 1, "t"),
    ]
