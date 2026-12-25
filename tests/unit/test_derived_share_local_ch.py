"""The deleted-row share statements on clickhouse-local, against the production table
definitions: exact counts of every row in the active parts and of the tombstones among
them, versions not yet merged counted and rows a lightweight delete masked left out.
Skips without the `clickhouse` binary."""

from __future__ import annotations

import pytest

from server.knowledge.store.derived_share import DERIVED_TABLES, TableShare, table_share
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import LocalCH, ddl

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)

# Ten rows of distinct keys per table, three of them tombstones; other columns take their
# defaults.
SEED = {
    "item_links": "INSERT INTO loom.item_links (org, namespace, owner_uri, removed) "
    "SELECT 'o', 'n', toString(number), number < 3 FROM numbers(10)",
    "item_link_ends": "INSERT INTO loom.item_link_ends (org, end_key, removed) "
    "SELECT 'o', number + 1, number < 3 FROM numbers(10)",
    "address_aliases": "INSERT INTO loom.address_aliases (org, alias_key, removed) "
    "SELECT 'o', number + 1, number < 3 FROM numbers(10)",
    "address_alias_owners": "INSERT INTO loom.address_alias_owners "
    "(org, namespace, owner_uri, removed) "
    "SELECT 'o', 'n', toString(number), number < 3 FROM numbers(10)",
    "document_facets": "INSERT INTO loom.document_facets "
    "(org, namespace, field, value, source_uri, removed) "
    "SELECT 'o', 'n', 'f', 'v', toString(number), number < 3 FROM numbers(10)",
    "document_facet_items": "INSERT INTO loom.document_facet_items "
    "(org, namespace, source_uri, removed) "
    "SELECT 'o', 'n', toString(number), number < 3 FROM numbers(10)",
    "entity_records": "INSERT INTO loom.entity_records (org, namespace, kind, key, origin, state) "
    "SELECT 'o', 'n', 'k', toString(number), 'catalog:s/op', "
    "if(number < 3, 'retired', 'live') FROM numbers(10)",
}


def test_every_table_has_a_seed() -> None:
    assert set(SEED) == set(DERIVED_TABLES)


@pytest.mark.parametrize("table", list(DERIVED_TABLES))
async def test_derived_deleted_share(table: str) -> None:
    got = await table_share(table, ch=LocalCH(ddl(table), SEED[table]))
    assert got == TableShare(table, 10, 3)
    assert got.share == 0.3


async def test_an_unmerged_version_counts_as_a_row() -> None:
    insert = "INSERT INTO loom.item_links (org, namespace, owner_uri, removed, version) "
    ch = LocalCH(
        ddl("item_links"),
        "SYSTEM STOP MERGES loom.item_links",
        insert + "VALUES ('o', 'n', 'doc', 0, 1)",
        insert + "VALUES ('o', 'n', 'doc', 1, 2)",
    )
    assert await table_share("item_links", ch=ch) == TableShare("item_links", 2, 1)


async def test_a_lightweight_deleted_row_counts_in_neither() -> None:
    ch = LocalCH(
        ddl("item_links"),
        SEED["item_links"],
        "DELETE FROM loom.item_links WHERE owner_uri = '9'",
    )
    assert await table_share("item_links", ch=ch) == TableShare("item_links", 9, 3)


@pytest.mark.parametrize("table", list(DERIVED_TABLES))
async def test_an_empty_table_reads_zero(table: str) -> None:
    got = await table_share(table, ch=LocalCH(ddl(table)))
    assert got == TableShare(table, 0, 0)
    assert got.share == 0.0
