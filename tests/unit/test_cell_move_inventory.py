"""`loom cell move`'s inventory (server/cli/cell_move_inventory.py) against both stores'
schemas: every table classed, an org-less table with a stated finder, a kept Postgres table
holding no memory content, no KeeperMap or fire-and-forget target constrained as `fenced`,
every view target classed with its view, no copied Postgres table drawing from a sequence,
every cascading child carried in its parent's unit, and `loom.orgs` never copied."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.cli import cell_move_inventory as inventory
from server.cli.cell_move_inventory import BY_ORG, CLASSES, COPIED, RULES
from server.erasure.store.steps_pg import PG_NO_MEMORY_CONTENT
from tests.unit._pg_tables import migrated_sql

_ROOT = Path(__file__).resolve().parents[2]
_CREATE_PG = re.compile(r"CREATE (?:UNLOGGED )?TABLE IF NOT EXISTS loom\.(\w+) \((.*?)\n\)", re.S)


def _pg_tables() -> dict[str, str]:
    """Each Postgres table the migrations leave, with its CREATE body (the last one)."""
    return dict(_CREATE_PG.findall(migrated_sql()))


def _ch_blocks() -> dict[str, str]:
    """Each object of schemas/schema.sql by its name, with its CREATE statement."""
    parts = re.split(
        r"\n-- (loom(?:_telemetry)?\.\w+)\n", (_ROOT / "schemas/schema.sql").read_text()
    )
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def _ch_tables() -> dict[str, str]:
    return {n: b for n, b in _ch_blocks().items() if "CREATE TABLE" in b}


def _has_org(body: str) -> bool:
    return re.search(r"^\s*`?org`?\s+\S", body, re.M) is not None


def test_every_postgres_table_is_classed() -> None:
    assert set(_pg_tables()) == set(inventory.POSTGRES)


def test_every_clickhouse_table_is_classed() -> None:
    assert set(_ch_tables()) == set(inventory.CLICKHOUSE)


@pytest.mark.parametrize("store", ["pg", "ch"])
def test_every_entry_names_a_class_and_a_rule_this_build_knows(store: str) -> None:
    tables = inventory.POSTGRES if store == "pg" else inventory.CLICKHOUSE
    assert {t.klass for t in tables.values()} <= CLASSES
    assert {t.rule for t in tables.values()} <= {"", *RULES}


@pytest.mark.parametrize("store", ["pg", "ch"])
def test_an_org_less_table_states_its_finder(store: str) -> None:
    bodies = _pg_tables() if store == "pg" else _ch_tables()
    tables = inventory.POSTGRES if store == "pg" else inventory.CLICKHOUSE
    by_org = {n for n, b in bodies.items() if _has_org(b)}
    unstated = sorted(n for n, t in tables.items() if n not in by_org and t.finder == BY_ORG)
    assert unstated == []
    # A table found by org has the column.
    assert sorted(n for n, t in tables.items() if t.finder == BY_ORG and n not in by_org) == []


def test_a_kept_postgres_table_holds_no_memory_content() -> None:
    kept = {n for n, t in inventory.POSTGRES.items() if t.klass == "kept"}
    assert kept
    assert sorted(n for n in kept if f"loom.{n}" not in PG_NO_MEMORY_CONTENT) == []


def test_no_keeper_map_table_is_copied() -> None:
    keeper = {n for n, b in _ch_tables().items() if re.search(r"ENGINE = KeeperMap", b)}
    assert keeper
    assert sorted(n for n in keeper if inventory.CLICKHOUSE[n].klass in COPIED) == []


def _view_targets() -> tuple[dict[str, set[str]], set[str], set[str]]:
    """Each insert-triggered view's target with its sources, each `APPEND` refresh's
    target, and each plain refresh's target."""
    triggered: dict[str, set[str]] = {}
    appended, rebuilt = set(), set()
    for body in _ch_blocks().values():
        if "CREATE MATERIALIZED VIEW" not in body:
            continue
        target = re.search(r"\bTO (loom(?:_telemetry)?\.\w+)", body)
        assert target is not None
        if "REFRESH" in body:
            (appended if "APPEND" in body else rebuilt).add(target.group(1))
        else:
            sources = set(re.findall(r"FROM (loom\.\w+)", body))
            triggered.setdefault(target.group(1), set()).update(sources)
    return triggered, appended, rebuilt


def test_every_view_target_is_classed_with_its_view() -> None:
    triggered, appended, rebuilt = _view_targets()
    ch = inventory.CLICKHOUSE
    assert sorted(t for t in triggered if ch[t].klass != "mv") == []
    assert sorted(t for t in appended if ch[t].klass != "refresh") == []
    assert sorted(t for t in rebuilt if ch[t].klass != "rebuilt") == []
    # An insert into a view's source folds into its target again at the target cell, so a
    # source waits for the staged copy, as do the targets.
    sources = set().union(*triggered.values())
    assert sorted(s for s in sources if ch[s].rule != "staged") == []
    assert sorted(t for t in triggered if ch[t].rule != "staged") == []
    # Nothing else is staged.
    staged = {n for n, t in ch.items() if t.rule == "staged"}
    assert staged == sources | set(triggered)


def test_a_copied_postgres_table_draws_from_no_sequence() -> None:
    sequence = re.compile(r"\b(?:small|big)?serial\b|GENERATED \w+ AS IDENTITY|nextval\(", re.I)
    drawn = {n for n, b in _pg_tables().items() if sequence.search(b)}
    assert sorted(n for n in drawn if inventory.POSTGRES[n].klass in COPIED) == []


def test_every_cascading_child_travels_in_its_parents_unit() -> None:
    cascades: dict[str, str] = {}
    for child, body in _pg_tables().items():
        for parent in re.findall(
            r"REFERENCES loom\.(\w+)(?:\s*\([^)]*\))?\s+ON DELETE CASCADE", body
        ):
            cascades[child] = parent
    copied = {c: p for c, p in cascades.items() if inventory.POSTGRES[c].klass in COPIED}
    assert copied
    assert {c: inventory.POSTGRES[c].parent for c in copied} == copied
    # A delete that cascades never reaches across what the move copies: a parent's class
    # copies it whenever its child's does.
    for child, parent in copied.items():
        assert inventory.POSTGRES[parent].klass == inventory.POSTGRES[child].klass
    # Only a cascade makes a parent.
    assert {n for n, t in inventory.POSTGRES.items() if t.parent} == set(copied)


def test_the_registry_is_never_copied() -> None:
    # A copy would land the source's change_seq in the target's loom.orgs, past the target's
    # own sequence, and every target process would skip every later sync write.
    assert inventory.POSTGRES["orgs"].klass == "registry"
    assert "orgs" not in inventory.cleared(inventory.POSTGRES)


def test_a_kept_table_is_neither_copied_nor_cleared() -> None:
    for store in (inventory.POSTGRES, inventory.CLICKHOUSE):
        kept = {n for n, t in store.items() if t.klass == "kept"}
        assert kept.isdisjoint(inventory.cleared(store))
        assert kept.isdisjoint(inventory.copied_now(store, inventory.PRECOPIED))
    assert inventory.CLICKHOUSE["loom.audit_log"].klass == "kept"


def test_a_refresh_target_waits_for_the_clock_rule() -> None:
    # An `APPEND` refresh folds only source rows past the high-water mark its target keeps,
    # and the copied sources' rows were written at the source before that mark: copied
    # without the clock rule, X's target rows would stay as they were at the copy. `plan`
    # refuses an org with rows there until the rule is built, and a clear deletes them.
    targets = {n for n, t in inventory.CLICKHOUSE.items() if t.klass == "refresh"}
    assert "loom_telemetry.sli_minute" in targets
    assert {inventory.CLICKHOUSE[n].rule for n in targets} == {"refresh"}
    waiting = inventory.waiting(inventory.CLICKHOUSE, inventory.COPIED)
    assert targets <= set(waiting)
    assert targets.isdisjoint(inventory.copied_now(inventory.CLICKHOUSE, inventory.PRECOPIED))
    assert targets <= set(inventory.cleared(inventory.CLICKHOUSE))
    staged = inventory.copied_now(inventory.CLICKHOUSE, inventory.PRECOPIED)
    assert "loom.memory" in staged


def test_a_security_mirror_waits_for_the_mirror_rule() -> None:
    # Only a head's deliveries write a mirror under the Postgres authority, and the mirror
    # guard refuses any other writer: a copy or a clear of one would fail at its write.
    from server.core import pg_code_repos, pg_registry

    mirrors = {n for n, t in inventory.CLICKHOUSE.items() if t.rule == inventory.MIRROR}
    assert mirrors == {pg_code_repos.MIRROR.table, pg_registry.MIRROR.table}
    # `plan` reads a mirror's rows in its Postgres head of the same name.
    assert {n.split(".", 1)[1] for n in mirrors} <= inventory.POSTGRES.keys()
    assert mirrors <= set(inventory.waiting(inventory.CLICKHOUSE, inventory.COPIED))
    assert mirrors.isdisjoint(inventory.copied_now(inventory.CLICKHOUSE, inventory.PRECOPIED))
    assert mirrors.isdisjoint(inventory.cleared(inventory.CLICKHOUSE))
    # Their Postgres heads are copied by their own rules.
    assert "namespaces" in inventory.copied_now(inventory.POSTGRES, inventory.PRECOPIED)
    assert inventory.POSTGRES["code_repos"].rule == "reseal"


# Every insert `server/` sends without waiting for it (`wait_for_async_insert = 0`), by
# module, with the tables it reaches: a move's constraint would refuse such an insert for
# every org in the server's buffer and nobody would know, so none of them is `fenced`.
_UNAWAITED = {
    "server/code/app/outcome.py": {"loom.code_search_outcome"},
    "server/code/store/index/search_memo.py": {"loom.code_search_memo"},
    "server/memory/app/consolidate.py": {"loom.consolidation_runs"},
    "server/memory/app/triple_projections.py": {"loom.derived_facts"},
    "server/code/app/common.py": {"loom.code_search_trace"},
    "server/memory/app/drops.py": {"loom.memory_drops"},
    "server/code/store/index/commit_cache.py": {"loom.code_commit_cache"},
    "server/llm/cache.py": {"loom.llm_response_cache"},
    "server/memory/app/projection_failures.py": {"loom.memory_chunk_sources"},
    "server/memory/app/chunk_projection.py": {"loom.memory_chunk_sources"},
    "server/memory/app/search_pages.py": {"loom.context_blobs"},
    "server/memory/app/projections.py": {"loom.entity_edges", "loom.entity_edge_memories"},
    "server/memory/app/search/telemetry.py": {"loom.search_trace_log", "loom.query_nodes"},
    "server/tasks/store/repo.py": {"loom.task_events"},
    "server/embedding/_cache.py": {"loom.embedding_cache"},
    "server/observability/write_trace.py": {"loom.write_trace"},
    "server/observability/audit.py": {"loom.audit_log"},
    "server/insights/store/cost.py": {"loom.agent_turn_usage"},
    "server/auth/keyring.py": {"loom.keyring_readers"},
}
_UNAWAITED_SITE = re.compile(r"\"wait_for_async_insert\": 0|unawaited_insert_settings\(\)(?!\s*->)")


def test_no_unawaited_insert_reaches_a_fenced_table() -> None:
    found = {
        str(p.relative_to(_ROOT))
        for p in (_ROOT / "server").rglob("*.py")
        if _UNAWAITED_SITE.search(p.read_text())
    }
    # ch_writes defines the settings and sends none.
    assert found - {"server/core/ch_writes.py"} == set(_UNAWAITED)
    fenced = sorted(
        t
        for tables in _UNAWAITED.values()
        for t in tables
        if inventory.CLICKHOUSE[t].klass == "fenced"
    )
    assert fenced == []
