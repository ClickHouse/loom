"""The Postgres-mode text of the SQL surface's conversation view (`mode_views`), and the
migration runner's statement, check and end-of-run step that keep it in place under
Postgres."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from server.core import pg
from server.core.schema import migrate as mig
from server.core.schema import mode_views
from server.core.schema.journal import created_objects, object_ddl, split_statements
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import CLICKHOUSE, ROOT, SURFACE_SOURCES, VIEWER, ddl, schema_view

NAME = "sql_v1_conversations"
VARIANT = mode_views.statement(NAME)
MIGRATIONS = sorted((ROOT / "schemas" / "migrations").glob("*.sql"))
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _clickhouse_only_view() -> str:
    return schema_view(NAME)


# What the variant reads: its two tables, and the SQL surface's sources with the
# ClickHouse-only tables they read.
TABLES = [
    *(ddl(t) for t in mode_views.MODE_VIEWS[NAME].reads if t not in SURFACE_SOURCES),
    *(ddl(t) for t in ("sql_access", "namespaces", "code_repos")),
    *(schema_view(v) for v in SURFACE_SOURCES),
]


class _Local:
    """The runner's client over clickhouse-local, for the check's one read."""

    def __init__(self, *setup: str) -> None:
        self.setup = list(setup)

    def query(self, sql: str, parameters: dict | None = None) -> SimpleNamespace:
        rows = clickhouse_local.run(self.setup, sql, parameters)
        return SimpleNamespace(result_rows=[[int(v) for v in r.values()] for r in rows])


@needs_clickhouse
def test_the_variant_has_the_columns_of_the_clickhouse_only_view() -> None:
    """A migration that changes the view's columns fails this until the variant follows."""
    variant = mode_views.statement(NAME).replace(f"loom.{NAME}", "loom.variant", 1)
    rows = clickhouse_local.run(
        [*TABLES, _clickhouse_only_view(), variant],
        "SELECT table, groupArray((name, type)) AS columns FROM "
        "(SELECT table, name, type FROM system.columns WHERE database = 'loom' "
        f"AND table IN ('{NAME}', 'variant') ORDER BY table, position) GROUP BY table",
    )
    columns = {r["table"]: r["columns"] for r in rows}
    assert columns["variant"] == columns[NAME]


@needs_clickhouse
def test_the_variant_leaves_out_tombstoned_turns_and_shows_the_saver() -> None:
    """A key a state version tombstones is out, another agent's copy of it stays, a
    stamped key stays out, an ungranted namespace stays out, and a state row that names a
    user is the turn's user. The grant names whoever `currentUser()` is inside a definer
    view: on clickhouse-local that is '' on some releases and the definer, `default`, on
    others."""
    rows = clickhouse_local.run(
        [
            *TABLES,
            mode_views.statement(NAME),
            VIEWER,
            "INSERT INTO loom.sql_access (user_name, org, namespace, granted) "
            "SELECT user_name, 'o', 'n', true FROM loom.viewer",
            "INSERT INTO loom.conversations (org, namespace, agent, user_id, thread_id, "
            "msg_id, content, ts, tombstoned_at) VALUES "
            "('o', 'n', 'a', '-', 't', 'm1', 'kept', '2026-01-01 00:00:00', NULL), "
            "('o', 'n', 'a', 'u', 't', 'm2', 'own user', '2026-01-01 00:00:01', NULL), "
            "('o', 'n', 'a', '-', 't', 'm3', 'compacted', '2026-01-01 00:00:02', NULL), "
            "('o', 'n', 'b', '-', 't', 'm3', 'peer copy', '2026-01-01 00:00:02', NULL), "
            "('o', 'n', 'a', '-', 't', 'm4', 'stamped', '2026-01-01 00:00:03', "
            "'2026-01-02 00:00:00'), "
            "('o', 'x', 'a', '-', 't', 'm5', 'ungranted', '2026-01-01 00:00:04', NULL)",
            "INSERT INTO loom.conversation_states (org, namespace, thread_id, agent, msg_id, "
            "user_id, tombstoned_at, ts, version) VALUES "
            "('o', 'n', 't', 'a', 'm1', 'saver', NULL, '2026-01-01 00:00:00', 1), "
            "('o', 'n', 't', 'a', 'm3', '-', '2026-01-02 00:00:00', '2026-01-01 00:00:02', 1)",
        ],
        f"SELECT agent, msg_id, user_id, content FROM loom.{NAME} "
        "WHERE thread_id = 't' ORDER BY msg_id, agent",
    )
    assert [tuple(r.values()) for r in rows] == [
        ("a", "m1", "saver", "kept"),
        ("a", "m2", "u", "own user"),
        ("b", "m3", "-", "peer copy"),
    ]


@needs_clickhouse
def test_the_check_tells_the_variant_from_the_clickhouse_only_text() -> None:
    """The stored SELECT and the variant go through the same formatter: the variant is
    current, the ClickHouse-only text is stale, and a missing table holds the step back,
    as it holds back the variant at a file's statement for the view."""
    assert mode_views.stale(_Local(*TABLES, mode_views.statement(NAME))) == []
    assert mode_views.stale(_Local(*TABLES, _clickhouse_only_view())) == [NAME]
    assert mode_views.tables_exist(_Local(*TABLES), NAME)
    without_states = [t for t in TABLES if "conversation_states" not in t]
    assert mode_views.stale(_Local(*without_states)) == []
    assert not mode_views.tables_exist(_Local(*without_states), NAME)


def _creates_the_view(stmt: str) -> bool:
    return ("create", "view", NAME) in object_ddl(stmt)


def test_a_statement_that_creates_or_replaces_the_view_names_it() -> None:
    """Of every statement of every migration, the ones the journal reads as creating the
    view are the ones matched; a statement that only names the view is not."""
    stmts = [s for f in MIGRATIONS for s in split_statements(f.read_text())]
    creating = [s for s in stmts if _creates_the_view(s)]
    assert len(creating) >= 6
    assert [s for s in stmts if mode_views.defined_by(s) == NAME] == creating
    for written in (
        f"create or replace view loom.{NAME} as select 1",
        f"/* why */\n-- and how\nCREATE OR REPLACE VIEW loom.{NAME} AS SELECT 1",
        f"CREATE VIEW IF NOT EXISTS `loom`.`{NAME}` AS SELECT 1",
        f'CREATE OR REPLACE VIEW "loom"."{NAME}" AS SELECT 1',
        f"CREATE OR REPLACE VIEW loom . {NAME}\nAS SELECT 1",
        f"CREATE OR REPLACE VIEW {NAME} AS SELECT 1",
    ):
        assert mode_views.defined_by(written) == NAME
    for other in (
        f"DROP VIEW IF EXISTS loom.{NAME}",
        f"GRANT SELECT ON loom.{NAME} TO reader",
        f"CREATE OR REPLACE VIEW loom.{NAME}_daily AS SELECT 1",
        f"CREATE OR REPLACE VIEW other.{NAME} AS SELECT 1",
        f"CREATE OR REPLACE VIEW LOOM.{NAME} AS SELECT 1",
        f"CREATE OR REPLACE VIEW loom.{NAME}$old AS SELECT 1",
        f"CREATE OR REPLACE VIEW loom.`{NAME}-old` AS SELECT 1",
        f"CREATE OR REPLACE VIEW `{NAME}`.`x` AS SELECT 1",
        f"CREATE OR REPLACE VIEW {NAME} . x AS SELECT 1",
        f"{'/* a */ ' * 40}SELECT 1",
        f"/* a */ x */ CREATE OR REPLACE VIEW loom.{NAME} AS SELECT 1",
        f"CREATE OR REPLACE VIEW loom.daily AS SELECT count() FROM loom.{NAME}",
        f"CREATE MATERIALIZED VIEW loom.{NAME} TO loom.t AS SELECT 1",
    ):
        assert mode_views.defined_by(other) is None


_READS_THE_VIEW = re.compile(rf"\b(?:FROM|JOIN)\s+loom\.{NAME}\b", re.I)


def _names_the_view_outside_a_read(stmt: str) -> bool:
    return re.search(rf"\b{NAME}\b", _READS_THE_VIEW.sub("", stmt)) is not None


def test_a_migration_names_the_view_only_to_define_it_or_to_read_it() -> None:
    """A statement that changes the view in a form `defined_by` does not match, such as a
    rename or an exchange into its name, would be sent as written under Postgres. So
    every statement of every migration that names the view outside a `FROM` or a `JOIN`
    is one `defined_by` matches."""
    named = [
        (f.name, stmt)
        for f in MIGRATIONS
        for stmt in split_statements(f.read_text())
        if _names_the_view_outside_a_read(stmt)
    ]
    assert len(named) >= 6
    assert [name for name, stmt in named if mode_views.defined_by(stmt) != NAME] == []
    for changing in (
        f"RENAME TABLE loom.x TO loom.{NAME}",
        f"EXCHANGE TABLES loom.x AND loom.{NAME}",
        f"CREATE OR REPLACE VIEW /* why */ loom.{NAME} AS SELECT 1",
    ):
        assert _names_the_view_outside_a_read(changing)
        assert mode_views.defined_by(changing) is None
    reading = f"CREATE VIEW loom.daily AS SELECT 1 FROM loom.t JOIN loom.{NAME} USING (org)"
    assert not _names_the_view_outside_a_read(reading)


# What a migration holds for the view: its ClickHouse-only text.
FILE_VIEW = f"CREATE OR REPLACE VIEW loom.{NAME} AS SELECT 1"
ADD = "ALTER TABLE loom.x ADD COLUMN IF NOT EXISTS a UInt8"
STATES = "CREATE TABLE IF NOT EXISTS loom.conversation_states (a UInt8) ENGINE = Memory"


class _Server:
    """The runner's client. `sent` is what it received, in order, with the files the ledger
    recorded between. `view` is the view statement it stored last and `tables` whether
    every table the variant reads exists: what the check reads."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.settings: dict[str, dict] = {}  # by statement, as it was last sent
        self.view = ""
        self.tables = True
        self.refuses = ""  # a statement the server refuses
        self.checks = 0

    def command(self, stmt: str, settings: dict | None = None) -> None:
        self.sent.append(stmt)
        self.settings[stmt] = dict(settings or {})
        if stmt == self.refuses:
            raise RuntimeError("Code: 60. UNKNOWN_TABLE")
        if _creates_the_view(stmt):
            self.view = stmt
        if stmt == STATES:
            self.tables = True

    def query(self, sql: str, parameters: dict) -> SimpleNamespace:
        assert sql == mode_views._CHECK and parameters["name"] == NAME
        self.checks += 1
        present = len(parameters["reads"]) - (0 if self.tables else 1)
        return SimpleNamespace(result_rows=[(present, int(self.view == VARIANT))])


@pytest.fixture
def runner(monkeypatch, tmp_path):
    """`migrate.main` under Postgres on the files under `tmp_path`, with the ledger, the
    lock and the server probes stubbed. `state.ch` is the server the statements reach."""
    state = SimpleNamespace(dir=tmp_path, ch=_Server(), applied={}, leases=0)

    def record(ch, name, checksum, **_) -> None:
        ch.sent.append(f"record {name}")

    def acquire(ch):
        state.leases += 1
        return SimpleNamespace(
            outcome="held", held=True, waited_s=0.0, renew_if_due=lambda: None, release=lambda: None
        )

    monkeypatch.setattr(mig, "FAILED_MIGRATION", "")
    monkeypatch.setattr(mig, "client", lambda: state.ch)
    monkeypatch.setattr(mig, "applied_migrations", lambda ch: dict(state.applied))
    monkeypatch.setattr(mig, "_acquire_lease", acquire)
    monkeypatch.setattr(mig, "_plain_install_refused", lambda ch: False)
    monkeypatch.setattr(mig, "_nlp_available", lambda ch: True)
    monkeypatch.setattr(mig, "_codec_settings", lambda ch: mig.NO_CODEC)
    monkeypatch.setattr(mig, "_sync_settings_accepted", lambda ch: frozenset())
    monkeypatch.setattr(mig, "_dimensions_setting_known", lambda ch: False)
    monkeypatch.setattr(mig, "ledger_uses_replicated_mergetree", lambda ch, configured: False)
    monkeypatch.setattr(mig, "_record", record)
    # the code-link queue's view is not there to drop (test_link_queue_view_drop.py)
    monkeypatch.setattr(mig.link_queue_view, "drop", lambda ch: False)
    # the table holds the wanted merge exclusion (test_chunks_text_index_merges.py)
    monkeypatch.setattr(mig.chunks_text_index_merges, "pending", lambda ch: None)
    # and every quorum table keeps its empty parts (test_quorum_parts.py)
    monkeypatch.setattr(mig.quorum_parts, "pending", lambda ch: [])
    monkeypatch.setattr(pg, "enabled", lambda: True)
    state.run = lambda: mig.main(["--migrations-dir", str(tmp_path)], check_server=False)
    return state


def _write(d, name: str, sql: str = f"{ADD};\n"):
    (d / name).write_text(sql)


def _applied(runner, name: str) -> dict[str, str]:
    return {name: mig._checksum((runner.dir / name).read_text())}


def test_a_file_that_replaces_the_view_sends_the_variant_in_the_statements_place(runner):
    """The tables the variant reads exist: the one statement sent for the view is the
    variant, where the file's statement stands, and the run's end finds it stored and
    sends nothing more. The variant reads `loom` tables, so it is sent with the setting
    a statement of a file that reads them is."""
    _write(runner.dir, "001_a.sql")
    _write(runner.dir, "002_view.sql", f"{ADD};\n{FILE_VIEW};\n{ADD};\n")
    _write(runner.dir, "003_b.sql")
    assert runner.run() == 0
    assert runner.ch.sent == [
        ADD,
        "record 001_a.sql",
        ADD,
        VARIANT,
        ADD,
        "record 002_view.sql",
        ADD,
        "record 003_b.sql",
    ]
    assert runner.ch.settings[VARIANT] == {"select_sequential_consistency": 1}


def test_a_file_that_stops_after_its_view_statement_sent_the_variant_for_it(runner):
    """A later statement of the file fails: the run stops on the file, unrecorded, and
    what it sent for the view is the variant."""
    refused = "ALTER TABLE loom.missing ADD COLUMN IF NOT EXISTS a UInt8"
    _write(runner.dir, "002_view.sql", f"{FILE_VIEW};\n{refused};\n")
    runner.ch.refuses = refused
    assert runner.run() == 1
    assert mig.FAILED_MIGRATION == "002_view.sql"
    assert runner.ch.sent == [VARIANT, refused]


def test_a_variant_the_server_refuses_at_the_files_statement_stops_the_run_on_the_file(runner):
    """The variant stands where the file's statement does, so its failure is the file's:
    the run names the file and does not record it."""
    _write(runner.dir, "002_view.sql", f"{FILE_VIEW};\n")
    runner.ch.refuses = VARIANT
    assert runner.run() == 1
    assert mig.FAILED_MIGRATION == "002_view.sql"
    assert runner.ch.sent == [VARIANT]


def test_an_error_the_file_tolerates_is_not_tolerated_for_the_variant(runner):
    """A file's `tolerate-error` covers the statements the file wrote. The variant is not
    one of them: the same error from it stops the run on the file, and from a statement
    of the file after it the error is skipped, as for any statement the file wrote."""
    tolerate = "-- loom: tolerate-error 60\n"
    _write(runner.dir, "002_view.sql", f"{tolerate}{FILE_VIEW};\n{ADD};\n")
    runner.ch.refuses = ADD
    assert runner.run() == 0
    assert runner.ch.sent == [VARIANT, ADD, "record 002_view.sql"]
    runner.ch.sent.clear()
    runner.ch.refuses = VARIANT
    assert runner.run() == 1
    assert mig.FAILED_MIGRATION == "002_view.sql"
    assert runner.ch.sent == [VARIANT]


def test_a_view_defined_before_its_tables_exist_takes_the_variant_at_the_runs_end(runner):
    """On a fresh install the view's file runs before the projection's table exists, and
    no state row exists before its table: the file's statement is sent as written, and
    the run's end puts the variant in once the table exists."""
    create = f"CREATE VIEW IF NOT EXISTS loom.{NAME} AS SELECT 1"
    runner.ch.tables = False
    _write(runner.dir, "002_view.sql", f"{create};\n")
    _write(runner.dir, "003_states.sql", f"{STATES};\n")
    assert runner.run() == 0
    assert runner.ch.sent == [
        create,
        "record 002_view.sql",
        STATES,
        "record 003_states.sql",
        VARIANT,
    ]


def test_a_run_with_nothing_pending_installs_the_variant_under_the_lease(runner):
    """A switch to Postgres with every file applied: the boot lists the view as pending
    and its runner puts the variant in; the next run sends no DDL and takes no lease."""
    _write(runner.dir, "001_a.sql")
    runner.applied = _applied(runner, "001_a.sql")
    runner.ch.view = FILE_VIEW
    assert mig.pending_names(runner.dir) == [f"view:{NAME}"]
    assert runner.run() == 0
    assert runner.ch.sent == [VARIANT] and runner.leases == 1

    assert mig.pending_names(runner.dir) == []
    assert runner.run() == 0
    assert runner.ch.sent == [VARIANT] and runner.leases == 1


def test_a_failed_replace_fails_the_run_and_names_the_view(runner):
    _write(runner.dir, "001_a.sql")
    runner.applied = _applied(runner, "001_a.sql")
    runner.ch.refuses = VARIANT
    assert runner.run() == 1
    assert mig.FAILED_MIGRATION == f"view:{NAME}"


def test_a_ledger_with_a_newer_file_keeps_its_view(runner):
    """An older build never puts its own variant back over a newer build's view."""
    _write(runner.dir, "001_a.sql")
    runner.applied = {**_applied(runner, "001_a.sql"), "002_newer.sql": "abc"}
    assert mig.pending_names(runner.dir) == []
    assert runner.run() == 0
    assert runner.ch.checks == 0 and runner.ch.sent == [] and runner.leases == 0


def test_a_file_a_newer_build_applied_while_the_run_waited_keeps_its_view(runner, monkeypatch):
    """The ledger is read again under the lease: a newer build that applied a file while
    this run waited for it keeps its view."""
    _write(runner.dir, "001_a.sql")
    runner.applied = _applied(runner, "001_a.sql")
    acquire = mig._acquire_lease

    def newer_meanwhile(ch):
        runner.applied["002_newer.sql"] = "abc"
        return acquire(ch)

    monkeypatch.setattr(mig, "_acquire_lease", newer_meanwhile)
    assert runner.run() == 0
    assert runner.leases == 1 and runner.ch.sent == []


def test_clickhouse_only_sends_the_files_text_and_no_check(runner, monkeypatch):
    monkeypatch.setattr(pg, "enabled", lambda: False)
    _write(runner.dir, "002_view.sql", f"{FILE_VIEW};\n")
    assert mig.pending_names(runner.dir) == ["002_view.sql"]  # the stubbed ledger is empty
    assert runner.run() == 0
    assert runner.ch.sent == [FILE_VIEW, "record 002_view.sql"]
    assert runner.ch.checks == 0


DEFINING = [f for f in MIGRATIONS if any(map(_creates_the_view, split_statements(f.read_text())))]


@pytest.mark.parametrize("path", DEFINING, ids=lambda f: f.name)
def test_each_migration_that_defines_the_view_is_sent_by_mode(path) -> None:
    """Through the statement loop, with the variant's tables present: under Postgres the
    variant stands where the file's statement for the view does, and under ClickHouse
    alone the file's statement is sent, under the user running the migration."""
    written = [s for s in split_statements(path.read_text()) if _creates_the_view(s)]
    postgres, clickhouse = _Server(), _Server()
    mig._apply_file(postgres, path, dry=False, postgres=True)
    mig._apply_file(clickhouse, path, dry=False)
    assert [s for s in postgres.sent if _creates_the_view(s)] == [VARIANT]
    assert [s for s in clickhouse.sent if _creates_the_view(s)] == [
        mig.definer_rewrite(s) for s in written
    ]
    assert clickhouse.checks == 0 and len(postgres.sent) == len(clickhouse.sent)


def _altered_tables(stmt: str) -> set[str]:
    return {found[1] for found in re.finditer(r"\bALTER\s+TABLE\s+loom\.(\w+)", stmt, re.I)}


@pytest.mark.parametrize("path", DEFINING, ids=lambda f: f.name)
def test_a_migration_creates_nothing_the_variant_reads_after_it_defines_the_view(path) -> None:
    """A statement for the view that runs before something the variant reads exists is
    sent as written, and the view keeps that text until the run's end; one that runs
    before a column the variant reads exists has its variant refused. So a file creates
    and alters what the variant reads before its statement for the view."""
    stmts = split_statements(path.read_text())
    first = next(i for i, s in enumerate(stmts) if _creates_the_view(s))
    later = {name for s in stmts[first + 1 :] for name in created_objects(s)}
    later |= {name for s in stmts[first + 1 :] for name in _altered_tables(s)}
    assert not later & set(mode_views.MODE_VIEWS[NAME].reads)
    assert _altered_tables("ALTER TABLE loom.conversations ADD COLUMN a UInt8") == {"conversations"}
