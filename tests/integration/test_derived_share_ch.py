"""The deleted-row share of the derived tables on a migrated ClickHouse: each table's
statement reads its one-byte tombstone column and nothing else, never with FINAL, and a
pass publishes the share of every table in the list.

The suite's ClickHouse is shared, so no case asserts a deployment-wide count. Skips
without LOOM_CH_HOST."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.core.ch import set_query_tag
from server.knowledge.store import derived_share
from server.knowledge.store.derived_share import DERIVED_TABLES
from server.knowledge.workers import derived_share as worker
from server.observability import metrics_gauges
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")


async def test_each_statement_reads_only_the_tombstone_column(ch_client: Any) -> None:
    tag = f"test.derived_share.{uuid.uuid4().hex[:12]}"
    set_query_tag(tag)
    for table in DERIVED_TABLES:
        await derived_share.table_share(table)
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
        # The one-byte column, plus a lightweight delete's mask where a part has one.
        assert read_bytes <= 2 * read_rows, (query, read_rows, read_bytes)
        assert "FINAL" not in query


async def test_the_pass_publishes_every_derived_table(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("derived-share")
    monkeypatch.setattr(metrics_gauges, "_derived_shares", {})
    ch_client.command(
        "INSERT INTO loom.item_links (org, namespace, owner_uri, asserter, relation, "
        "to_address, to_key, basis, authority, actor, source_class, removed) VALUES "
        "({org:String}, 'docs', 'guide.md', 'stated:text', 'cites', 'faq.md', 1, 'stated', "
        "'strong', 'test', 'derived', 0), "
        "({org:String}, 'docs', 'guide.md', 'stated:text', 'cites', 'old.md', 2, 'stated', "
        "'strong', 'test', 'derived', 1)",
        parameters={"org": org},
    )
    try:
        outcome = await worker.run_pass()
    finally:
        # item_link_ends_mv copied the links' ends; the copy goes first, as erasure orders it.
        for table in ("item_link_ends", "item_links"):
            ch_client.command(
                f"DELETE FROM loom.{table} WHERE org = {{org:String}}", parameters={"org": org}
            )
    assert outcome["failed"] == 0, outcome
    assert outcome["tables_checked"] == len(DERIVED_TABLES)
    readings = dict(metrics_gauges._derived_shares)
    assert set(readings) == set(DERIVED_TABLES)
    assert all(0.0 <= share <= 1.0 for share, _, _ in readings.values())
    assert readings["item_links"][1] >= 1
