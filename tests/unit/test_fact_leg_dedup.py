"""The fact leg reads each row's head, the version FINAL keeps, through a set of each row
identity's highest version (`fact_sql.head_rows_sql`) in place of FINAL."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.app.retrieval import vector_search
from server.memory.domain.search_types import SearchQuery
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, LocalCH

_FACT = "{internal_limit:UInt32}"  # the fact read's LIMIT: no other statement binds it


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
    assert "FROM loom.memory_embeddings AS e\n" in sql
    assert "memory_embeddings AS e FINAL" not in sql
    assert sql.count("max(e.version)") == 1


def _version(key: str, version: int, *, text: str = "t", tombstoned: bool = False) -> str:
    """One version of `key`, in an insert, so a part, of its own; its vector is the
    query's."""
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
        " embedding_model, embedding_dim, version, valid_at, created_at, last_reinforced_at,"
        " tombstoned_at)"
        f" SELECT 'o', 'n', 'a', '-', '-', '{key}', 'semantic', 'private', '{text}',"
        " arrayWithConstant(3072, toFloat32(0.1)), arrayWithConstant(3072, toFloat32(0.1)),"
        " 'fake', 3072, "
        f"{version}, toDateTime(0), toDateTime(0), toDateTime(0),"
        f" {'toDateTime(1)' if tombstoned else 'NULL'}"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_search_serves_each_row_s_head_whatever_parts_hold_its_versions() -> None:
    """A revised row serves its newest version alone, a row whose newest version is a
    tombstone serves nothing, and a version written twice is read twice and served once."""
    ch = _Recorded(
        # no merge collapses the versions before the read
        "SYSTEM STOP MERGES loom.memory_embeddings",
        _version("revised", 1, text="old"),
        _version("revised", 2, text="new"),
        _version("deleted", 1),
        _version("deleted", 2, tombstoned=True),
        _version("twice", 1),
        _version("twice", 1),
        _version("kept", 1),
    )

    hits = await vector_search(_q(query_vec=[0.1] * 3072), ch=ch)  # type: ignore[arg-type]

    parts = await ch.query_all("SELECT count() AS n FROM system.parts WHERE active")
    assert parts == [{"n": 7}]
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
