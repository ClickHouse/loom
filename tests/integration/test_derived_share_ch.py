"""The deleted-row share of the derived tables on a migrated ClickHouse: each table's
statement reads its one-byte tombstone column, plus the delete mask of a part that has
one, and no other column, never with FINAL, and a pass publishes the share of every table
in the list.

The suite's ClickHouse is shared, so no case asserts a deployment-wide count; each case
writes a row of every table under an org of its own, so no statement reads an empty
table, and deletes them after. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from server.core.ch import set_query_tag
from server.knowledge.store.derived_share import DERIVED_TABLES, table_share
from server.knowledge.workers import derived_share as worker
from server.observability import metrics_gauges
from tests.integration._in_process import stores
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

# A row of each base table, and for item_links a tombstone beside its live row; each view
# copies its base table's rows into the copy it keeps under another key.
SEED = (
    "INSERT INTO loom.item_links (org, namespace, owner_uri, asserter, relation, to_address, "
    "to_key, basis, authority, actor, source_class, removed) VALUES "
    "({org:String}, 'docs', 'guide.md', 'stated:text', 'cites', 'faq.md', 1, 'stated', "
    "'strong', 'test', 'derived', 0), "
    "({org:String}, 'docs', 'guide.md', 'stated:text', 'cites', 'old.md', 2, 'stated', "
    "'strong', 'test', 'derived', 1)",
    "INSERT INTO loom.address_aliases (org, alias_key, namespace, canonical_address, "
    "owner_uri, alias_address, reason, actor, source_class) VALUES "
    "({org:String}, 1, 'docs', 'guide.md', 'guide.md', 'old-guide.md', 'moved', 'test', "
    "'derived')",
    "INSERT INTO loom.document_facets (org, namespace, field, value, source_uri, value_type, "
    "rule_id, revision, actor, source_class) VALUES "
    "({org:String}, 'docs', 'status', 'draft', 'guide.md', 'keyword', 'status', 1, 'test', "
    "'derived')",
    "INSERT INTO loom.entity_records (org, namespace, kind, key, origin) VALUES "
    "({org:String}, 'docs', 'service', 'checkout', 'catalog:services')",
)
# The tables SEED fills, each copy before its base table, as erasure orders them.
SEEDED = (
    "item_link_ends",
    "address_alias_owners",
    "document_facet_items",
    "item_links",
    "address_aliases",
    "document_facets",
    "entity_records",
)


@pytest.fixture
def seeded(ch_client: Any) -> Iterator[str]:
    """An org that holds a row of every table of the list, deleted after the test."""
    org = unique_org("derived-share")
    for statement in SEED:
        ch_client.command(statement, parameters={"org": org})
    try:
        yield org
    finally:
        for table in SEEDED:
            ch_client.command(
                f"DELETE FROM loom.{table} WHERE org = {{org:String}}", parameters={"org": org}
            )


async def test_each_statement_reads_at_most_two_bytes_a_row_without_final(
    ch_client: Any, seeded: str
) -> None:
    assert set(SEEDED) == set(DERIVED_TABLES)
    tag = f"test.derived_share.{uuid.uuid4().hex[:12]}"
    set_query_tag(tag)
    async with stores():
        for table in DERIVED_TABLES:
            await table_share(table)
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT query, read_rows, read_bytes FROM system.query_log "
        "WHERE type = 'QueryFinish' AND query_kind = 'Select' "
        "AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String})) "
        "AND position(query, 'AS deleted_rows FROM loom.') > 0 AND event_date >= yesterday()",
        parameters={"tag": tag, "tag_sp": f"{tag} "},
    ).result_rows
    assert len(rows) == len(DERIVED_TABLES), rows
    for query, read_rows, read_bytes in rows:
        # Every table holds the case's rows: a statement that read none proves nothing.
        assert read_rows > 0, query
        # The one-byte column, plus a lightweight delete's mask where a part has one.
        assert read_bytes <= 2 * read_rows, (query, read_rows, read_bytes)
        assert "FINAL" not in query


async def test_the_pass_publishes_every_derived_table(
    seeded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metrics_gauges, "_derived_shares", {})
    async with stores():
        outcome = await worker.run_pass()
    assert outcome["failed"] == 0, outcome
    assert outcome["tables_checked"] == len(DERIVED_TABLES)
    readings = dict(metrics_gauges._derived_shares)
    assert set(readings) == set(DERIVED_TABLES)
    assert all(0.0 <= share <= 1.0 for share, _, _ in readings.values())
    assert readings["item_links"][1] >= 1
