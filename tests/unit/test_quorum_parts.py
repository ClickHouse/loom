"""The migration runner's step that turns `remove_empty_parts` off on the replicated tables
that take sequential quorum inserts (`server.core.schema.quorum_parts`): which tables it
names, the statements it sends, the runs that reach it, and that a backup taken with or
without the setting restores. What the setting changes on two replicas is
tests/integration/test_quorum_parts_replicas.py."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from server.cli import doctor
from server.core.hashing import sha256_text
from server.core.schema import migrate as _migrate
from server.core.schema import quorum_parts as step
from server.core.schema.partition_layout import TENANT_PARTITIONED
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

SERVER = Path(step.__file__).parents[2]
KEPT, LATER = "remove_empty_parts = 0", "min_bytes_for_wide_part = 0"
ENGINE_KEPT_FIRST = (
    "ReplicatedMergeTree ORDER BY x SETTINGS remove_empty_parts = 0, index_granularity = 8192"
)
ENGINE_BARE = "ReplicatedMergeTree ORDER BY x SETTINGS index_granularity = 8192"
ENGINE_KEPT_LAST = (
    "ReplicatedMergeTree ORDER BY x SETTINGS index_granularity = 8192, remove_empty_parts = 0"
)
ENGINE_ON = "ReplicatedMergeTree ORDER BY x SETTINGS remove_empty_parts = 1"
# Each module that sends such an insert, and the tables it sends it to, kept by hand.
WRITERS = {
    "core/audit_keys.py": {"audit_keys"},
    "core/authority_copy.py": {"authority_copy"},
    # `loom.storage_authority`'s probes and rows.
    "cli/authority_mover.py": {"storage_authority"},
    "core/pg_profile.py": {"storage_authority"},
    "insights/store/security_canary.py": {"security_canaries"},
    "knowledge/store/document_purge.py": {"label_item_sets"},
    "memory/store/label_item_sets.py": {"label_item_sets"},
    "memory/store/label_removals.py": {"label_removals"},
    "memory/store/label_sets.py": {"label_sets", "label_removals"},
    "memory/store/publication_requests.py": {"publication_requests"},
    "memory/store/run_reads.py": {"run_reads"},
    # The tables that register a mirror.
    "core/pg_mirrors.py": {"code_repos", "namespaces"},
}


def _sends(tree: ast.AST) -> bool:
    """Whether a module builds the settings of an insert with `insert_quorum_parallel` 0."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if name in ("sequential_quorum_insert_settings", "quorum_insert_settings"):
                return True
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "insert_quorum_parallel"
                    and isinstance(value, ast.Constant)
                    and value.value == 0
                ):
                    return True
    return False


def test_every_module_that_sends_a_sequential_quorum_insert_has_its_tables_named() -> None:
    """A new module fails here; a new table in one of `WRITERS` is added there by hand."""
    found = {
        str(path.relative_to(SERVER))
        for path in SERVER.rglob("*.py")
        if _sends(ast.parse(path.read_text()))
    }
    assert found - {"core/ch_writes.py"} == set(WRITERS)
    assert set().union(*WRITERS.values()) == set(step.TABLES)


def test_every_mirrored_table_is_named() -> None:
    """A module that registers another mirror fails here."""
    from server.core import pg_code_repos, pg_registry

    registers = {p.name for p in SERVER.rglob("*.py") if "pg_mirrors.register(" in p.read_text()}
    assert registers == {"pg_code_repos.py", "pg_registry.py"}
    for mirror in (pg_code_repos.MIRROR, pg_registry.MIRROR):
        assert mirror.table.removeprefix("loom.") in step.TABLES


class _CH:
    def __init__(self, engines: dict[str, str]) -> None:
        self.engines = engines
        self.commands: list[tuple[str, Any]] = []
        self.fail: Exception | None = None

    def query(self, sql: str, parameters: Any = None, **_: Any) -> Any:
        assert sql == step.KEEPING_SQL
        assert parameters == {"db": "loom", "tables": list(step.TABLES)}
        return type("Result", (), {"result_rows": list(self.engines.items())})()

    def command(self, stmt: str, settings: Any = None) -> None:
        if self.fail is not None:
            raise self.fail
        self.commands.append((stmt, settings))


def test_only_a_table_that_removes_empty_parts_gets_the_statement() -> None:
    """And one with another setting after it, which a restore target would have before it."""
    ch = _CH(
        {
            "code_repos": ENGINE_KEPT_LAST,
            "label_sets": ENGINE_KEPT_FIRST,
            "namespaces": ENGINE_BARE,
            "run_reads": ENGINE_ON,
        }
    )
    assert step.apply(ch, lambda stmt: {"alter_sync": 3}) == 0
    moved = "(RESET SETTING remove_empty_parts), (MODIFY SETTING remove_empty_parts = 0)"
    assert ch.commands == [
        (f"ALTER TABLE loom.label_sets {moved}", {"alter_sync": 3}),
        ("ALTER TABLE loom.namespaces (MODIFY SETTING remove_empty_parts = 0)", {"alter_sync": 3}),
        (f"ALTER TABLE loom.run_reads {moved}", {"alter_sync": 3}),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_statement_leaves_the_setting_last_and_a_rerun_sends_nothing() -> None:
    """On a table a later file gave another setting: `RESTORE` compares their order."""
    later = "ALTER TABLE loom.audit_keys MODIFY SETTING min_bytes_for_wide_part = 0"
    first = f"ALTER TABLE loom.audit_keys MODIFY SETTING {KEPT}"
    before = [ddl("audit_keys"), first, later]
    read = "SELECT engine_full FROM system.tables WHERE name = 'audit_keys'"
    (row,) = run(before, read)
    (sent,) = step.pending(_CH({"audit_keys": row["engine_full"]}))
    (row,) = run([*before, sent], read)
    assert row["engine_full"].endswith("min_bytes_for_wide_part = 0, remove_empty_parts = 0")
    assert step.pending(_CH({"audit_keys": row["engine_full"]})) == []


def test_the_doctor_names_each_table_the_migrate_has_still_to_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, dict[str, Any]]] = []
    rows = [{"name": "code_repos", "engine_full": ENGINE_KEPT_LAST}]

    def read(_settings: Any, sql: str, params: dict[str, Any]) -> list[dict[str, str]]:
        asked.append((sql, params))
        return rows

    monkeypatch.setattr(doctor, "_doctor_ch_query", read)
    assert doctor._doctor_empty_parts_check(None)[:2] == ("remove_empty_parts", doctor.PASS)
    sql = step.KEEPING_SQL + " FORMAT JSONEachRow"
    assert asked == [(sql, {"db": "loom", "tables": list(step.TABLES)})]
    rows += [
        {"name": "label_sets", "engine_full": ENGINE_KEPT_FIRST},
        {"name": "namespaces", "engine_full": ENGINE_BARE},
    ]
    _name, grade, detail = doctor._doctor_empty_parts_check(None)
    assert grade == doctor.WARN and detail.startswith("loom.label_sets, loom.namespaces: ")
    assert "`loom migrate`" in detail


def test_the_doctor_line_warns_on_an_unreadable_catalog_and_is_skipped_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_: object) -> list[dict[str, str]]:
        raise ConnectionError("down")

    monkeypatch.setattr(doctor, "_doctor_ch_query", boom)
    assert doctor._doctor_empty_parts_check(None)[1] == doctor.WARN
    assert "remove_empty_parts" in [n for n, _, _ in doctor._doctor_ch_read_checks(None)]


def test_a_server_with_no_replicated_table_gets_no_statement() -> None:
    ch = _CH({})
    assert step.apply(ch, lambda stmt: {}) == 0
    assert ch.commands == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_only_a_replicated_table_not_partitioned_by_org_is_asked_about() -> None:
    """The step's read over rows of `system.tables`, each partition key as ClickHouse prints
    it. `label_sets` and `label_removals` have made-up ones, for the two edges of the match."""
    rows = {
        "audit_keys": ("ReplicatedReplacingMergeTree", ""),
        "authority_copy": ("SharedMergeTree", ""),
        "code_repos": ("ReplacingMergeTree", ""),
        "label_sets": ("ReplicatedReplacingMergeTree", "(org, toYYYYMM(at))"),
        "label_removals": ("ReplicatedReplacingMergeTree", "cityHash64(org_id)"),
        "namespaces": ("ReplicatedReplacingMergeTree", "org"),
        "run_reads": ("ReplicatedMergeTree", "toYYYYMM(first_read_at)"),
        "security_canaries": ("ReplicatedMergeTree", "toYYYYMM(started_at)"),
        "documents": ("ReplicatedReplacingMergeTree", ""),
    }
    values = ", ".join(f"('loom', '{t}', '{e}', '{p}', '{e}')" for t, (e, p) in rows.items())
    setup = [
        "CREATE TABLE loom.tables (database String, name String, engine String,"
        " partition_key String, engine_full String) ENGINE = Memory",
        f"INSERT INTO loom.tables VALUES {values}",
    ]
    found = run(
        setup,
        step.KEEPING_SQL.replace("system.tables", "loom.tables"),
        {"db": "loom", "tables": list(step.TABLES)},
    )
    assert [r["name"] for r in found] == [
        "audit_keys",
        "label_removals",
        "run_reads",
        "security_canaries",
    ]
    by_org = run(
        setup,
        step.BY_ORG_SQL.replace("system.tables", "loom.tables"),
        {"db": "loom", "tables": list(step.TABLES)},
    )
    assert [r["name"] for r in by_org] == ["label_sets", "namespaces"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("backed_up", "migrated"),
    [
        ((), ()),
        ((), (KEPT,)),
        ((KEPT,), ()),
        ((KEPT,), (KEPT,)),
        ((LATER,), (LATER, KEPT)),
        ((LATER, KEPT), (LATER,)),
        # A source that took a file's setting after this one, and did not run the step since.
        ((KEPT, LATER), (LATER, KEPT)),
        ((KEPT, LATER), (LATER,)),
    ],
)
async def test_a_backup_restores_over_a_table_that_took_its_setting(
    tmp_path: Path, backed_up: tuple[str, ...], migrated: tuple[str, ...]
) -> None:
    """ClickHouse's own `RESTORE` of `loom.audit_keys` into a table a migrate made, after
    the restore's step. Without the step it refuses each that differs, in the order of the
    settings alone too. Another setting is a migration's, so both have it or neither."""
    config, backup = tmp_path / "config.xml", f"File('{tmp_path}/backups/1')"
    config.write_text(
        f"<clickhouse><backups><allowed_path>{tmp_path}/backups</allowed_path></backups>"
        "</clickhouse>"
    )
    copy = "_restore_0123456789ab_audit_keys"

    def sent(setup: list[str], sql: str, params: Any = None) -> list[dict[str, Any]]:
        return run(["USE loom", *setup], sql, params, path=tmp_path / "data", config=config)

    def table(name: str, settings: tuple[str, ...]) -> list[str]:
        return [ddl(name), *(f"ALTER TABLE loom.{name} MODIFY SETTING {s}" for s in settings)]

    class _Local:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return sent([], sql, params)

        async def execute(self, sql: str, settings: Any = None) -> None:
            sent([sql], "SELECT 1")

    sent(table("audit_keys", backed_up), f"BACKUP TABLE loom.audit_keys TO {backup}")
    sent(
        ["DROP TABLE loom.audit_keys SYNC", *table("audit_keys", migrated)],
        f"RESTORE TABLE loom.audit_keys AS loom.{copy} FROM {backup} SETTINGS structure_only = 1",
    )
    restore = f"RESTORE TABLE loom.audit_keys FROM {backup}"
    if backed_up != migrated:
        with pytest.raises(AssertionError, match="different definition"):
            sent([], restore)
    await step.take_from(_Local(), {"loom.audit_keys": f"loom.{copy}"})
    assert [r["status"] for r in sent([], restore)] == ["RESTORED"]


def test_the_only_table_that_can_be_partitioned_by_org_is_the_registrys_mirror() -> None:
    """The step leaves it out where it is, by its partition key."""
    assert TENANT_PARTITIONED.keys() & set(step.TABLES) == {"namespaces"}


def test_a_dry_run_prints_the_statement_and_sends_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    ch = _CH({"namespaces": ENGINE_BARE})
    assert step.apply(ch, lambda stmt: {}, dry=True) == 0
    assert ch.commands == []
    assert f"ALTER TABLE loom.namespaces (MODIFY SETTING {KEPT})" in capsys.readouterr().out


def test_a_refused_statement_fails_the_run_and_names_the_setting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ch = _CH({"namespaces": ENGINE_BARE})
    ch.fail = RuntimeError("refused")
    monkeypatch.setattr(_migrate, "FAILED_MIGRATION", "")
    monkeypatch.setattr(_migrate.chunks_text_index_merges, "pending", lambda ch: None)
    monkeypatch.setattr(_migrate, "sync_policy", lambda ch: _migrate.NO_SYNC)
    assert _migrate._table_settings(ch, dry=False) == 1  # type: ignore[arg-type]
    assert _migrate.FAILED_MIGRATION == "setting:remove_empty_parts"
    assert "remove_empty_parts" in capsys.readouterr().err


@pytest.mark.parametrize("files", [False, True], ids=["nothing pending", "a file pending"])
@pytest.mark.parametrize("dry", [False, True], ids=["applies", "dry run"])
def test_a_run_reaches_the_step_with_and_without_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, files: bool, dry: bool
) -> None:
    text = "SELECT 1;\n"
    (tmp_path / "900_new.sql").write_text(text)
    applied = {} if files else {"900_new.sql": sha256_text(text)}
    ran: list[bool] = []
    monkeypatch.setattr(_migrate, "client", lambda: object())
    monkeypatch.setattr(_migrate, "_plain_install_refused", lambda ch: False)
    monkeypatch.setattr(_migrate, "ledger_uses_replicated_mergetree", lambda ch, configured: False)
    monkeypatch.setattr(_migrate, "applied_migrations", lambda ch: applied)
    monkeypatch.setattr(_migrate, "_apply_pending", lambda *a, **k: 0)
    monkeypatch.setattr(_migrate, "_apply_under_lease", lambda *a: 0)
    monkeypatch.setattr(_migrate.chunks_text_index_merges, "pending", lambda ch: None)
    monkeypatch.setattr(
        _migrate.quorum_parts, "apply", lambda ch, waits, *, dry: ran.append(dry) or 0
    )
    args = ["--migrations-dir", str(tmp_path), *(["--dry-run"] if dry else [])]
    assert _migrate.main(args, check_server=False) == 0
    assert ran == [dry]
