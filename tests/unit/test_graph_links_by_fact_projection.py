"""The row-link tables keep a second order, by fact.

`loom.entity_triple_rows` and `loom.entity_edge_rows` are sorted by `memory_id`; the
`by_fact` projection sorts each part by the triple or the pair. These tests pin what
the schema dump must carry for it and the order of the migration's statements. That
ClickHouse reads it is checked against a server
(`tests/integration/test_graph_link_projection.py`).
"""

from __future__ import annotations

import re

import pytest

from server.core.paths import MIGRATIONS_DIR
from server.core.schema.journal import split_statements
from tests.unit.schema_ddl import ddl

_FACT = {
    "entity_triple_rows": "subject, relation, object",
    "entity_edge_rows": "entity_a, entity_b",
}
_OWN_ORDER = {
    "entity_triple_rows": (
        "org, namespace, memory_id, user_id, content_sha256, subject, relation, object, inferred"
    ),
    "entity_edge_rows": "org, namespace, memory_id, user_id, content_sha256, entity_a, entity_b",
}


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text)


@pytest.mark.parametrize("table", sorted(_FACT))
def test_schema_dump_carries_the_projection_and_its_settings(table: str) -> None:
    # Fails when the dump loses the projection, sorts it by another key, or drops a
    # setting: without the first a ReplacingMergeTree refuses the projection, without
    # the second a lightweight delete is refused on the table.
    squashed = _squash(ddl(table))
    assert (
        "PROJECTION by_fact ( SELECT * ORDER BY org, namespace,"
        f" {_FACT[table]}, memory_id, content_sha256 )"
    ) in squashed
    assert "deduplicate_merge_projection_mode = 'rebuild'" in squashed
    assert "lightweight_mutation_projection_mode = 'rebuild'" in squashed
    # The table's own order stays the one a write and an erasure ask in.
    assert f"ORDER BY ({_OWN_ORDER[table]})" in squashed


@pytest.mark.parametrize("table", sorted(_FACT))
def test_the_migration_sets_adds_then_materializes(table: str) -> None:
    # Fails when the projection is added before the settings that allow it, when the
    # parts stored before the migration are never given it, or when a statement
    # cannot run a second time.
    (path,) = MIGRATIONS_DIR.glob("*_graph_links_by_fact.sql")
    statements = [_squash(s) for s in split_statements(path.read_text())]
    steps = [s for s in statements if f"loom.{table} " in s]
    assert [s.split(f"loom.{table} ", 1)[1].split(" ", 2)[:2] for s in steps] == [
        ["MODIFY", "SETTING"],
        ["ADD", "PROJECTION"],
        ["MATERIALIZE", "PROJECTION"],
    ]
    assert "ADD PROJECTION IF NOT EXISTS by_fact" in steps[1]
