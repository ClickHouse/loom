"""Each statement the document index's store renders for one of its graph tables names
that table and no other (`server/knowledge/store/vector_index.py`), and every function
that takes a table by name refuses any other name before it sends a statement
(`IndexSpec.checked_table`).

A defect these fail on: a statement of one graph table that reads or writes another,
a table name taken from anywhere but the class's fixed list of tables, and a function
that lets another table's name into a statement or sends one before it checks.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import pytest

from server.core.vectors.index import budget, staging
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.memory.store import chunk_vector_index as memory_chunk_repo
from server.memory.store import vector_index as memory_repo

TABLES = DOCUMENT_INDEX.tables
# A documents graph table named in a statement; the staging table is no graph table.
_GRAPH = re.compile(r"\bloom\.chunk_vectors(?:_\d)?\b")
# Names that are no graph table of the documents index.
OTHERS = (
    "loom.chunks",
    "loom.memory_vectors",
    "loom.chunk_vectors_staging",
    "loom.chunk_vectors_5",
    "chunk_vectors_2",
    "loom.chunk_vectors_2 FINAL",
)


class _Unsent:
    """A client no statement may reach."""

    _client = object()

    async def query_all(self, sql: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
        raise AssertionError(f"sent: {sql}")

    async def query_one(self, sql: str, *_: Any, **__: Any) -> dict[str, Any] | None:
        raise AssertionError(f"sent: {sql}")

    async def execute(self, sql: str, *_: Any, **__: Any) -> None:
        raise AssertionError(f"sent: {sql}")

    async def insert(self, table: str, *_: Any, **__: Any) -> None:
        raise AssertionError(f"inserted into {table}")


def _rendered(table: str) -> list[str]:
    """Every statement the store renders for the graph table `table`: the walk's reads of
    an expiring index differ from the plain ones in their missing and fill reads alone."""
    plain, expiring = repo.WALK_READS.of(table, 0), repo.WALK_READS.of(table, 30)
    return [
        *repo.COPIES[table],
        *(repo.COUNTS[table, tail, ttl] for tail in (False, True) for ttl in (False, True)),
        repo.CANDIDATES[table],
        repo.candidates_of_stored(table),
        repo.WARM_EACH[table],
        plain.missing,
        plain.fill,
        plain.partition_ids,
        plain.sample_one,
        expiring.missing,
        expiring.fill,
        staging.replace_sql(DOCUMENT_INDEX, table),
    ]


@pytest.mark.parametrize("table", TABLES)
def test_each_statement_of_a_graph_table_names_that_table_alone(table: str) -> None:
    rendered = _rendered(table)
    assert len(rendered) == len(set(rendered)) == 7 + 4 + 3 + 6 + 1
    assert repo.WALK_READS.of(table).table == repo.WALK_READS.of(table, 30).table == table
    for sql in rendered:
        assert set(_GRAPH.findall(sql)) == {table}, sql


def test_the_store_renders_the_statements_of_the_classs_tables_alone() -> None:
    """The per-table statements are keyed by the class's fixed list and nothing else; the
    walk's reads add the staging table."""
    assert set(repo.COPIES) == set(repo.CANDIDATES) == set(repo.WARM_EACH) == set(TABLES)
    assert {table for table, _tail, _expiring in repo.COUNTS} == set(TABLES)
    assert set(repo.WALK_READS.plain) == set(repo.WALK_READS.expiring)
    assert set(repo.WALK_READS.plain) == {*TABLES, DOCUMENT_INDEX.staging_table}


@pytest.mark.parametrize("name", OTHERS)
async def test_a_name_that_is_no_graph_table_of_the_index_is_refused_before_any_statement(
    name: str,
) -> None:
    ch: Any = _Unsent()
    at = {"model": "m", "ch": ch}
    read = {"model": "m", "count": 10, "candidate_list": 64, "seconds": 1, "ch": ch}
    calls = (
        lambda: repo.insert_index_rows([{"namespace": "docs"}], table=name, ch=ch),
        lambda: repo.copy_revision_rows(
            "acme",
            "docs",
            "doc://a",
            revision=1,
            upto_version=2,
            to_namespace="docs",
            to_version=3,
            dim=4,
            stamp=(0, 0, 0),
            created_at=datetime(2026, 1, 2),
            table=name,
            **at,
        ),
        lambda: repo.copy_revisions_rows(
            "acme",
            "docs",
            [],
            dim=4,
            stamp=(0, 0, 0),
            created_at=datetime(2026, 1, 2),
            table=name,
            **at,
        ),
        lambda: repo.fill_versions("acme", "docs", "doc://a", [], dim=4, table=name, **at),
        lambda: repo.counts("acme", "docs", after="", upto=None, table=name, **at),
        lambda: repo.parts("acme", "docs", table=name, **at),
        lambda: repo.candidates("acme", ["docs"], vector=[0.5], table=name, **read),
        lambda: repo.warm("acme", "docs", of=("doc://a", 0, 1), table=name, **read),
        lambda: budget.table_parts(DOCUMENT_INDEX, name, ch=ch),
        lambda: budget.org_parts(DOCUMENT_INDEX, name, "acme", ch=ch),
    )
    for call in calls:
        with pytest.raises(ValueError, match="no graph table"):
            await call()
    with pytest.raises(ValueError, match="no graph table"):
        DOCUMENT_INDEX.checked_table(name)
    with pytest.raises(ValueError, match="no graph table"):
        staging.replace_sql(DOCUMENT_INDEX, name)
    if name != DOCUMENT_INDEX.staging_table:
        with pytest.raises(ValueError, match="no build statements"):
            repo.WALK_READS.of(name)
        with pytest.raises(ValueError, match="no build statements"):
            await repo.missing("acme", "docs", dim=4, after="", upto="~", table=name, **at)


# Each memory index store, its spec, a key of its own, and two names that are no graph
# table of its index: another index's graph table and its own staging table. The memory
# index's store is a scope's (`ScopeStore`).
_MEMORY_STORES = (
    (
        memory_repo.ScopeStore("private"),
        MEMORY_INDEX,
        ("private", "a", "-", "-", "k", 1, "value"),
        "loom.chunk_vectors",
    ),
    (memory_chunk_repo, MEMORY_CHUNK_INDEX, ("s", 0, "a" * 64, 1), "loom.memory_vectors"),
)


@pytest.mark.parametrize(
    ("store", "spec", "key", "name"),
    [
        (store, spec, key, name)
        for store, spec, key, other in _MEMORY_STORES
        for name in (other, spec.staging_table)
    ],
)
async def test_each_memory_store_refuses_any_table_but_its_one_graph_table(
    store: Any, spec: Any, key: tuple[Any, ...], name: str
) -> None:
    ch: Any = _Unsent()
    read = {"model": "m", "count": 10, "candidate_list": 64, "seconds": 1, "ch": ch}
    calls = (
        lambda: store.counts("acme", "docs", model="m", after="", upto=None, table=name, ch=ch),
        lambda: store.parts("acme", "docs", model="m", table=name, ch=ch),
        lambda: store.warm("acme", "docs", of=key, table=name, **read),
        lambda: budget.table_parts(spec, name, ch=ch),
    )
    for call in calls:
        with pytest.raises(ValueError, match="no graph table"):
            await call()
    with pytest.raises(ValueError, match="no graph table"):
        staging.replace_sql(spec, name)
