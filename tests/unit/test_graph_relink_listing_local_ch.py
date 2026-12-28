"""The relink pass's list of the namespaces that hold links (`store.namespaces_from`) on
clickhouse-local against the production tables: the namespaces of all four link tables
in order from the place asked, that place included, cut at the limit; a read that starts
past a large namespace reads none of its granules, and one cut before a large namespace
reads only its first granules."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.memory.store import graph_relink as store
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

GRANULE = 64
# The links of each large namespace: 'big' in two tables, before the others, and 'n9'
# after them.
BIG = 5000
_TABLES = (
    "entity_triple_memories",
    "entity_edge_memories",
    "entity_triple_rows",
    "entity_edge_rows",
)
_SEED = (
    "INSERT INTO loom.entity_triple_memories (org, namespace, subject, relation, object,"
    f" memory_key) SELECT 'acme', 'big', toString(number), 'r', 'o', 'k' FROM numbers({BIG})",
    "INSERT INTO loom.entity_edge_rows (org, namespace, memory_id, user_id, content_sha256,"
    f" entity_a, entity_b) SELECT 'acme', 'big', generateUUIDv4(), 'u', '', toString(number),"
    f" 'b' FROM numbers({BIG})",
    "INSERT INTO loom.entity_edge_rows (org, namespace, memory_id, user_id, content_sha256,"
    f" entity_a, entity_b) SELECT 'acme', 'n9', generateUUIDv4(), 'u', '', toString(number),"
    f" 'b' FROM numbers({BIG})",
    # One more namespace in each table, and one in a later org.
    "INSERT INTO loom.entity_triple_memories (org, namespace, subject, relation, object,"
    " memory_key) VALUES ('acme', 'n1', 's', 'r', 'o', 'k')",
    "INSERT INTO loom.entity_edge_memories (org, namespace, entity_a, entity_b, memory_key)"
    " VALUES ('acme', 'n2', 'a', 'b', 'k'), ('zeta', 'z', 'a', 'b', 'k')",
    "INSERT INTO loom.entity_triple_rows (org, namespace, memory_id, user_id, content_sha256,"
    " subject, relation, object) VALUES ('acme', 'n3', generateUUIDv4(), 'u', '', 's', 'r', 'o')",
    "INSERT INTO loom.entity_edge_rows (org, namespace, memory_id, user_id, content_sha256,"
    " entity_a, entity_b) VALUES ('acme', 'n4', generateUUIDv4(), 'u', '', 'a', 'b')",
)


class Measured:
    """A client over the database kept under `path` that keeps the rows each statement
    read. A read stops at the end of the block in hand: one granule here, and about
    eight of the tables' own granules at the default block size."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.read: list[int] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        rows, read = rows_read(sql, params, path=self.path, settings={"max_block_size": GRANULE})
        self.read.append(read)
        return rows


@pytest.fixture(scope="module")
def kept(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("relink-listing")
    setup = [
        ddl(table).replace("index_granularity = 8192", f"index_granularity = {GRANULE}")
        for table in _TABLES
    ]
    setup += [*_SEED, *(f"OPTIMIZE TABLE loom.{table} FINAL" for table in _TABLES)]
    run(setup, "SELECT 1", path=path)
    return path


@pytest.mark.parametrize(
    ("start", "limit", "listed"),
    [
        (
            ("", ""),
            10,
            [("acme", "big"), ("acme", "n1"), ("acme", "n2"), ("acme", "n3"), ("acme", "n4")]
            + [("acme", "n9"), ("zeta", "z")],
        ),
        (("acme", "n2"), 2, [("acme", "n2"), ("acme", "n3")]),
        (("acme", "n5"), 10, [("acme", "n9"), ("zeta", "z")]),
        (("zeta", "zz"), 10, []),
    ],
)
async def test_the_listing_names_every_link_tables_namespaces_from_its_place_on(
    kept: Path, start: tuple[str, str], limit: int, listed: list[tuple[str, str]]
) -> None:
    # Fails when a table's namespaces are left out, the place asked is passed, or the
    # list is not cut at the limit in the tables' order.
    org, namespace = start
    ch = Measured(kept)
    assert await store.namespaces_from(ch, org=org, namespace=namespace, limit=limit) == listed


async def test_a_listing_that_starts_past_a_large_namespace_reads_none_of_it(kept: Path) -> None:
    # Fails when the bound is spelled as a tuple comparison, which the primary key does
    # not take: every listing would read each table from its first row.
    ch = Measured(kept)
    listed = await store.namespaces_from(ch, org="acme", namespace="c", limit=2)
    assert listed == [("acme", "n1"), ("acme", "n2")]
    (read,) = ch.read
    assert read <= len(_TABLES) * 2 * GRANULE, read


async def test_a_listing_stops_at_its_namespaces_in_each_table(kept: Path) -> None:
    # Fails when a table's read is not cut at the listing's size: it would read every
    # link of the large namespace after the one listed.
    ch = Measured(kept)
    listed = await store.namespaces_from(ch, org="acme", namespace="n4", limit=1)
    assert listed == [("acme", "n4")]
    (read,) = ch.read
    assert read <= len(_TABLES) * 2 * GRANULE, read
