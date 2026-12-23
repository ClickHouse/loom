"""Every table that names a memory by key or id is purged with an extractor decision or
says why not, and likewise with a row derived from one a provider's terms purge: a table
added with such a column and in neither map of a pair fails here, and so does a
ClickHouse table the purge deletes from outside the journal paths it holds, or one its
name prune deletes from that neither lists.
Postgres tables are pinned in tests/unit/test_pg_authority.py, and the purge's Postgres
deletes are held to their path by `DELETE_SITES` in
tests/unit/test_governance_removal_paths.py."""

from __future__ import annotations

from server.core import governance_journal
from server.erasure.app import entity_names
from server.memory.store import decision_purge
from tests.unit.schema_ddl import columns, tables

_KEYED = {
    "memory_key",
    "memory_keys",
    "memory_id",
    "parent_memory_key",
    "cited_keys",
    "window_keys",
}
_CH = {t for t in decision_purge.DECISION_PURGE_TABLES if not t.startswith("pg:")}
_DERIVED_CH = {t for t in decision_purge.DERIVED_PURGE_TABLES if not t.startswith("pg:")}
# Each purge's map of the tables it deletes from and its map of those it leaves.
_MAPS = (
    (_CH, decision_purge.NOT_PURGED),
    (_DERIVED_CH, decision_purge.DERIVED_NOT_PURGED),
)
# A table whose store enters a path of its own for the purge's delete, and the path.
_OWN_PATH = {"loom.decision_sources": "store.derived"}


def test_every_table_naming_a_memory_is_purged_or_says_why_not() -> None:
    named = {f"loom.{t}" for t in tables() if _KEYED & set(columns(t))}
    for purged, left in _MAPS:
        assert named - purged - set(left) == set()
        assert not purged & set(left)


def test_the_derived_purge_takes_every_table_of_the_decision_purge() -> None:
    """A derived row is any writer's: what the purge takes of a decision it takes of the
    row, and the tables left only because they hold no decision it takes too. A derived
    extractor decision's own edges are its own cascade's."""
    derived = set(decision_purge.DERIVED_PURGE_TABLES)
    assert set(decision_purge.DECISION_PURGE_TABLES) - derived == {"loom.decision_sources"}
    assert "loom.decision_sources" in decision_purge.DERIVED_NOT_PURGED


def test_every_purged_clickhouse_table_is_inside_a_path_the_purge_holds() -> None:
    """The purge runs inside `decision.purge`: a delete on a table neither that path nor
    the store's own holds counts a governance bypass in the running server."""
    paths = governance_journal.REMOVAL_PATHS
    for table, path in _OWN_PATH.items():
        assert table in paths[path].tables, f"{path} does not hold {table}"
    outside = sorted((_CH | _DERIVED_CH) - paths["decision.purge"].tables - set(_OWN_PATH))
    assert not outside, f"add {outside} to decision.purge in server/core/governance_journal.py"


def test_the_purge_lists_every_table_the_name_prune_deletes_from() -> None:
    """The purge prunes its names (`entity_names.prune_names`): a table added to the prune
    is one the purge says it deletes from and one its journal path holds."""
    pruned = set(entity_names.PRUNED_TABLES)
    assert pruned <= set(decision_purge.DECISION_PURGE_TABLES)
    assert pruned <= governance_journal.REMOVAL_PATHS["decision.purge"].tables


def test_every_reason_says_something() -> None:
    for why in (
        *decision_purge.DECISION_PURGE_TABLES.values(),
        *decision_purge.NOT_PURGED.values(),
        *decision_purge.DERIVED_PURGE_TABLES.values(),
        *decision_purge.DERIVED_NOT_PURGED.values(),
    ):
        assert len(why) >= 20, why


def test_every_listed_table_exists() -> None:
    for purged, left in _MAPS:
        assert {t.removeprefix("loom.") for t in purged | set(left)} <= tables()


def test_the_mutation_tables_carry_a_projection() -> None:
    from tests.unit.schema_ddl import ddl

    for table in decision_purge.MUTATION_TABLES:
        assert "PROJECTION" in ddl(table), table
