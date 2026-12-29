"""Every table the decision purge deletes from is classed for a move
(`decision_moves.MOVE_TABLES`): a move's source side is that purge, so a table it gains
must say whether the move writes it at the target first, rebuilds it there, or drops it."""

from __future__ import annotations

from server.memory.app.decision_moves import MOVE_TABLES
from server.memory.store.decision_purge import DECISION_PURGE_TABLES


def test_every_table_the_purge_deletes_from_is_classed() -> None:
    """Fails when the purge deletes from a table no class names, or a class names a table
    the purge leaves."""
    assert set(MOVE_TABLES) == set(DECISION_PURGE_TABLES)


def test_each_class_is_one_of_three_with_its_reason() -> None:
    """Fails when an entry's class is another word, or it gives no reason."""
    for table, (move, why) in MOVE_TABLES.items():
        assert move in ("copied", "rederived", "dropped"), table
        assert why.strip(), table


def test_the_rows_a_decision_is_read_by_are_copied() -> None:
    """Fails when a row a moved decision is read, found or judged by is not written at the
    target before the purge: its head and versions, its records, its edges, its reviews,
    and its search documents."""
    for table in (
        "loom.memory",
        "loom.memory_versions",
        "pg:loom.memory_current",
        "loom.memory_records",
        "loom.memory_record_fields",
        "pg:loom.records",
        "loom.decision_sources",
        "loom.decision_reviews",
        "loom.memory_embeddings",
    ):
        assert MOVE_TABLES[table][0] == "copied", table
