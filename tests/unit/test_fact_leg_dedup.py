"""The fact leg reads each row's head, the version FINAL keeps, through a set of each row
identity's highest version (`fact_sql.head_test_sql`) in place of FINAL."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.app.retrieval import fact_sql, vector_search
from server.memory.domain.search_types import SearchQuery
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, FACT_READ, RecordedCH, ddl

_DAY = datetime(2025, 1, 1, tzinfo=UTC)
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
    legs = [s for s in ch.calls if FACT_READ in s]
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
    # its filter holds sets the condition cache would key by part name alone
    assert "use_query_condition_cache = 0," in sql


def _head_set_prewhere(sql: str) -> str:
    """The PREWHERE of the fact read's head set."""
    start = sql.index("max(e.version)")
    return sql[sql.index("PREWHERE", start) : sql.index("GROUP BY", start)]


_NARROWED = [
    pytest.param(
        {"user_id": "u", "session_id": "s"},
        (
            "e.agent = {agent:String}",
            "e.user_id = {user_id:String}",
            "e.session_id = {session_id:String}",
        ),
        id="agent, user and session",
    ),
    pytest.param({"session_id": "s"}, ("e.session_id = {session_id:String}",), id="session"),
    pytest.param(
        {"session_ids": ["s1", "s2"]},
        ("e.session_id IN {session_ids:Array(String)}",),
        id="session set",
    ),
]
_WHOLE = pytest.param({"agent": "*"}, (), id="whole namespace")
# The read's other filters, on a row's state or on other tables
_FILTERED = pytest.param(
    {
        "run_id": "r",
        "memory_type": "decision",
        "tags": ["t"],
        "since": _DAY,
        "until": _DAY,
        "reviewed_only": True,
        "category": "c",
    },
    ("e.agent = {agent:String}",),
    id="every other filter",
)


@pytest.mark.asyncio
@pytest.mark.parametrize(("narrowed", "tests"), _NARROWED)
async def test_a_narrowed_read_builds_the_head_set_of_its_own_rows(
    narrowed: dict[str, Any], tests: tuple[str, ...]
) -> None:
    """The set tests the read's agent, user, session and model, the same for every version
    of a row, so a read narrowed to them groups its own rows, not the namespace's."""
    ch = _CH()
    await vector_search(_q(**narrowed), ch=ch)  # type: ignore[arg-type]
    head_set = _head_set_prewhere(_fact_leg(ch))
    for test in (*tests, "e.embedding_model = {model:String}"):
        assert test in head_set


@pytest.mark.asyncio
@pytest.mark.parametrize(("narrowed", "tests"), [_WHOLE, *_NARROWED, _FILTERED])
async def test_the_head_set_tests_identity_columns_alone(
    narrowed: dict[str, Any], tests: tuple[str, ...]
) -> None:
    """A test of a row's state in the set would make an older version the head. The org is
    not in the row identity, so the set's own org test keeps it to one tenant."""
    ch = _CH()
    await vector_search(_q(**narrowed), ch=ch)  # type: ignore[arg-type]
    head_set = _head_set_prewhere(_fact_leg(ch))
    assert "e.org = {org:String}" in head_set
    assert "SELECT" not in head_set  # no other table's rows, such as a category's
    assert all(test in head_set for test in tests)
    columns = set(re.findall(r"\be\.(\w+)", head_set))
    assert columns <= {"org", *_IDENTITY}, columns - {"org", *_IDENTITY}
    if not tests:
        assert "agent" not in columns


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
    """A search serves the rows FINAL keeps: a revised row's newest version alone, whichever
    month's partition holds the older one, and nothing of a row whose newest version is a
    tombstone. A version written twice is read twice and served once."""
    ch = RecordedCH(
        *EMBEDDINGS,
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
        "SELECT count() AS n, uniqExact(partition) AS months FROM system.parts"
        " WHERE active AND database = 'loom' AND table = 'memory_embeddings'"
    )
    assert parts == [{"n": 7, "months": 2}]
    final = await ch.query_all(
        "SELECT memory_key, version FROM loom.memory_embeddings FINAL WHERE tombstoned_at IS NULL"
    )
    heads = sorted((r["memory_key"], r["version"]) for r in final)
    assert heads == [("kept", 1), ("revised", 2), ("twice", 1)]
    read = next(rows for sql, _, rows in ch.answers if FACT_READ in sql)
    assert sorted((r["memory_key"], r["version"]) for r in read) == sorted([*heads, ("twice", 1)])
    assert sorted((h.memory_key, h.version) for h in hits) == heads
    assert {h.memory_key: h.content_excerpt for h in hits}["revised"] == "new"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_of_two_identities_with_one_hash_the_one_with_the_newer_head_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Here every row of the namespace takes one hash: the identity whose newest version is
    the highest is read, and no version of the other, its head or one it superseded."""
    monkeypatch.setattr(fact_sql, "_ROW_IDENTITY", "e.namespace")
    ch = RecordedCH(
        *EMBEDDINGS,
        "SYSTEM STOP MERGES loom.memory_embeddings",
        _version("older", 1),
        _version("older", 2),
        _version("newer", 3),
    )

    hits = await vector_search(_q(query_vec=[0.1] * 3072), ch=ch)

    assert [(h.memory_key, h.version) for h in hits] == [("newer", 3)]
