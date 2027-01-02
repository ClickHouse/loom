"""The purge undo's DELETE on `clickhouse local`: it removes the one row the restore
wrote, by its version, and leaves the delete's row of the same source, which is then the
document's label head."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.store import restore as restore_store
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)


def test_the_purge_undo_deletes_only_the_row_the_restore_wrote(tmp_path: Path) -> None:
    # One part, not folded on insert: no merge can fold the two rows before the DELETE.
    rows = (
        "INSERT INTO loom.documents (org, namespace, source_uri, version, superseded_at)"
        " SETTINGS optimize_on_insert = 0 VALUES"
        " ('acme', 'team', 'doc://a', 7, now()), ('acme', 'team', 'doc://a', 9, NULL)"
    )

    async def scenario() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        ch = clickhouse_local.KeptCH(
            tmp_path,
            clickhouse_local.ddl("documents"),
            clickhouse_local.ddl("document_label_heads"),
            clickhouse_local.view("document_label_heads_mv"),
        )
        await ch.execute(rows)
        await restore_store.delete_row("acme", "team", "doc://a", 9, ch=ch)  # type: ignore[arg-type]
        documents = await ch.query_all("SELECT version FROM loom.documents")
        heads = await ch.query_all(
            "SELECT version, superseded_at IS NOT NULL AS deleted"
            " FROM loom.document_label_heads FINAL"
        )
        return documents, heads

    documents, heads = asyncio.run(scenario())
    assert [r["version"] for r in documents] == [7]
    assert heads == [{"version": 7, "deleted": 1}]
