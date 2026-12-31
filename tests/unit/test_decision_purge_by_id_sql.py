"""The decision purge's reads by memory id (real SQL on clickhouse-local): the ids of a
purge a row of the namespace at another key holds (`ids_at_other_keys`), which every step
by id then skips, and the residue check's count of the rows each table a delete by id
takes (`residue` with `by_id`)."""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any

import pytest

from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import decision_purge as store
from tests.unit import clickhouse_local

needs_clickhouse = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)

ORG, NS, KEY = "o", "acl-team", "decision:aaaaaaaaaaaaaaaa~0123456789abcdef"
OTHER_KEY = "decision:bbbbbbbbbbbbbbbb~0123456789abcdef"


def _row(key: str, memory_id: str, *, namespace: str = NS, **over: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_id": memory_id,
        "value": "We retry three times.",
        "version": 1,
        **over,
    }


@needs_clickhouse
async def test_the_ids_a_row_at_another_key_holds_are_found_in_any_version(
    tmp_path: Path,
) -> None:
    """Of a purge's ids, those a row of the namespace at a key outside the purge holds: a
    head, a tombstone, or a version only the history holds. An id held only at the purged
    keys, or at another key of another namespace, is not. Fails when a decision living on
    at another key is missed, whose reviews and rows by id the purge would then take."""
    ch = clickhouse_local.KeptCH(
        tmp_path, clickhouse_local.ddl("memory"), clickhouse_local.ddl("memory_versions")
    )
    own, head, tombstone, history, apart = (str(uuid.uuid4()) for _ in range(5))
    await ch.insert(
        "loom.memory",
        [
            _row(KEY, own),
            _row(OTHER_KEY, head),
            _row("decision:c", tombstone, tombstoned_at="2026-06-02 00:00:00"),
            _row(OTHER_KEY, apart, namespace="other"),
        ],
    )
    await ch.insert("loom.memory_versions", [_row(KEY, own), _row("decision:d", history)])
    ids = {own, head, tombstone, history, apart}
    found = await store.ids_at_other_keys(ORG, NS, [KEY], ids, ch=ch)  # type: ignore[arg-type]
    assert found == {head, tombstone, history}
    assert await store.ids_at_other_keys(ORG, NS, [KEY], set(), ch=ch) == set()  # type: ignore[arg-type]


@needs_clickhouse
async def test_the_residue_by_id_counts_every_table_a_delete_by_id_takes(tmp_path: Path) -> None:
    """A key whose ids the caller read from its edges, no version holding them: each table
    a delete by id takes holds one row under such an id, a conflict on either side, and
    the residue check by id counts each for the key, under no other namespace's rows and
    no other id's. Without `by_id` none counts. Fails when a table's column or type does
    not bind, or when a table the purge deletes by id from is left out, so a key whose
    rows by id are left reads as purged whole."""
    # Every table a purge's delete binds the ids in, and the review records it deletes by
    # id (`decision_reviews.delete_by_memory_ids`).
    deleted = {
        (table, column)
        for table, where in (*store._DELETES, *store._AFTER_GRAPH)
        for column in re.findall(r"(\w*memory_id) IN \{ids:Array\(UUID\)\}", where)
    }
    assert set(store.BY_ID_TABLES) == deleted | {("loom.decision_reviews", "memory_id")}
    tables = sorted({table for table, _column in store.BY_ID_TABLES})
    ch = clickhouse_local.KeptCH(
        tmp_path,
        *(
            clickhouse_local.ddl(t.removeprefix("loom."))
            for t in (
                "loom.memory",
                "loom.memory_versions",
                "loom.entity_edge_rows",
                "loom.entity_triple_rows",
                *tables,
            )
        ),
    )
    left, other = str(uuid.uuid4()), str(uuid.uuid4())
    for table, column in store.BY_ID_TABLES:
        for memory_id, namespace in ((left, NS), (left, "other"), (other, NS)):
            row = {"org": ORG, "namespace": namespace, column: memory_id}
            if table == "loom.memory_record_conflicts":
                # Its sort key names no memory id: each conflict its own record.
                row["incoming_record_id"] = str(uuid.uuid4())
            await ch.insert(table, [row])
    ids = {KEY: {left}}
    got = await store.residue(ORG, NS, [KEY], ids, by_id=True, ch=ch)  # type: ignore[arg-type]
    assert got == {KEY: len(store.BY_ID_TABLES)}
    assert await store.residue(ORG, NS, [KEY], ids, ch=ch) == {}  # type: ignore[arg-type]
