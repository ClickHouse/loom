"""`loom instance absorb` between two deployments under the Postgres authority: each
Postgres table of an org is copied, drained first, left behind or derived again, and the
copy lands before the identity tables, so nobody of the orgs signs in to a half copy
(server/cli/consolidate_pg.py)."""

from __future__ import annotations

import contextlib
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import absorb_objects, instance_absorb, move_ch, move_pg
from server.cli import consolidate_ch as cc
from server.cli import consolidate_pg as cp
from server.code.domain.index import paths_jobs, scip_jobs
from server.core.sealed_columns import STORED, STORED_PG
from server.erasure.store import org_scope
from server.identity.domain import transfer_jobs
from tests.unit._absorb_client import FakeClient, opening
from tests.unit._pg_tables import migrated_sql
from tests.unit.schema_ddl import pg_column_lines

# When the source's row of a refusal was written.
_TAKEN_AT = datetime(2030, 1, 1)


def _pg_org_tables() -> dict[str, str]:
    """Each Postgres table with an `org` column: its body."""
    return {
        name: body
        for name, body in re.findall(
            r"CREATE (?:UNLOGGED )?TABLE IF NOT EXISTS loom\.(\w+) \((.*?)\n\)[^;\n]*;",
            migrated_sql(),
            re.S,
        )
        if re.search(r"^\s*org ", body, re.M)
    }


def test_every_org_table_of_postgres_has_one_absorb_class() -> None:
    classes = [set(cp.CARRIED), set(cp.DRAINED), set(cp.LEFT_BEHIND), set(cp.REBUILT)]
    erased = {t.table for t in org_scope.PG_ORG_BATCHES} | set(org_scope.PG_ORG_KEPT)
    erased |= {org_scope.PG_ORG_PUBLISHED}
    assert set().union(*classes) == {t.removeprefix("loom.") for t in erased}
    assert set().union(*classes) == set(_pg_org_tables())
    assert sum(len(c) for c in classes) == len(set().union(*classes)), "a table has two classes"
    for reason in [*cp.DRAINED.values(), *cp.LEFT_BEHIND.values(), *cp.REBUILT.values()]:
        assert len(reason) >= 20, reason


def test_the_hourly_tables_are_the_carried_tables_partitioned_by_an_hour() -> None:
    """A carried table partitioned by range of a time has its partitions for the copied
    rows' hours added first (`HOURLY`): a row of an hour this deployment holds no
    partition of fails the copy. Each is named with the column its migration partitions
    by."""
    ranged = {
        name: column
        for name, column in re.findall(
            r"CREATE TABLE IF NOT EXISTS loom\.(\w+) \([^;]*?\n\) PARTITION BY RANGE \((\w+)\);",
            migrated_sql(),
        )
    }
    assert dict(cp.HOURLY) == ranged
    assert set(cp.HOURLY) <= cp.CARRIED


async def test_the_partitions_added_are_those_of_the_orgs_hours_of_each_hourly_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One add for each distinct UTC hour of the orgs' rows of each `HOURLY` table, each in
    a transaction of its own on this deployment's session; only those it attached count."""
    from server.core import hourly_partitions

    h1, h2, h3 = (datetime(2030, 1, 1, h, tzinfo=UTC) for h in (3, 4, 9))
    hours = {"memory_journal": [h1, h2], "knowledge_published": [h3]}
    read: list[tuple[str, tuple[Any, ...]]] = []

    class Source:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            read.append((sql, args))
            table = re.search(r"FROM loom\.(\w+) ", sql)
            assert table, sql
            return [{"h": h} for h in hours[table.group(1)]]

    class Here:
        transactions = 0

        @contextlib.asynccontextmanager
        async def _open(self) -> Any:
            Here.transactions += 1
            yield

        def transaction(self) -> Any:
            return self._open()

    added: list[tuple[str, datetime]] = []

    async def add(conn: Any, table: str, hour: datetime) -> bool:
        added.append((table, hour))
        return hour != h2  # h2's partition is attached already

    monkeypatch.setattr(hourly_partitions, "add_partition_in", add)
    assert await cp._add_partitions(Source(), Here(), ["acme"]) == 2
    assert added == [("memory_journal", h1), ("memory_journal", h2), ("knowledge_published", h3)]
    assert Here.transactions == 3
    assert [sql for sql, _ in read] == [
        f"SELECT DISTINCT date_trunc('hour', {column}, 'UTC') AS h FROM loom.{table} "
        "WHERE org = ANY($1)"
        for table, column in cp.HOURLY.items()
    ]
    assert all(args == (["acme"],) for _, args in read)


async def test_the_copy_takes_the_lock_each_hourly_table_s_partition_drops_try() -> None:
    """The copy's session takes the lock the partition drops try (`drop_lock_sql`) and the
    adds wait on (`partition_lock_sql`) for each `HOURLY` table, and lets its close free
    them."""
    from server.core import hourly_partitions

    sent: list[str] = []

    class Here:
        async def execute(self, sql: str, *args: Any) -> None:
            sent.append(sql)

    await cp._lock_partitions(Here())
    keys = [hourly_partitions.lock_key(t) for t in cp.HOURLY]
    assert sent == [f"SELECT pg_advisory_lock({k})" for k in keys]
    for table, key in zip(cp.HOURLY, keys, strict=True):
        assert key in hourly_partitions.drop_lock_sql(table)
        assert key in hourly_partitions.partition_lock_sql(table)


def test_each_restated_column_is_one_of_a_carried_table_s() -> None:
    """A column `RESTATED` names takes the value it holds here, so the row-hash check skips
    it: each is a column of a table the copy brings."""
    for table, columns in cp.RESTATED.items():
        assert table in cp.CARRIED, table
        have = {name for name, _ in pg_column_lines(f"loom.{table}")}
        assert set(columns) <= have, f"{table}: {set(columns) - have}"


def test_what_refuses_the_last_pass_reads_columns_its_table_has() -> None:
    bodies = _pg_org_tables()
    keywords = {"true", "not", "and", "is", "null", "in"}
    for table, (cond, what) in cp.OWED.items():
        assert table in bodies, table
        words = set(re.findall(r"[a-z_]+", re.sub(r"'[^']*'", "", cond.lower()))) - keywords
        for column in words:
            assert re.search(rf"^\s*{column} ", bodies[table], re.M), f"{table}.{column}"
        assert what


def test_every_trigger_on_a_carried_table_is_known() -> None:
    sql = migrated_sql()
    found = set(re.findall(r"CREATE TRIGGER (\w+)\s+[^;]*?\bON loom\.(\w+)", sql, re.S))
    on_carried = {name for name, table in found if table in cp.CARRIED}
    assert on_carried == set(cp.KNOWN_TRIGGERS)


def test_each_column_a_trigger_on_a_carried_table_sets_is_left_out_of_the_check() -> None:
    """A row trigger the copy fires sets its column to this deployment's value, which no
    longer matches the source's, so the row-hash check skips it (`STAMPED`): an ended
    erasure's `end_recorded_at`, on this Postgres's clock."""
    sql = migrated_sql()
    bodies = dict(
        re.findall(r"FUNCTION loom\.(\w+)\(\) RETURNS trigger.*?\$\$(.*?)\$\$", sql, re.S)
    )
    triggers = re.findall(
        r"CREATE TRIGGER \w+\s+[^;]*?\bON loom\.(\w+)[^;]*?EXECUTE FUNCTION loom\.(\w+)\(\)",
        sql,
        re.S,
    )
    stamped: dict[str, set[str]] = {}
    for table, function in triggers:
        columns = set(re.findall(r"NEW\.(\w+)\s*:=", bodies[function]))
        if table in cp.CARRIED and columns:
            stamped.setdefault(table, set()).update(columns)
    assert stamped == {"erasure_ledger": {"end_recorded_at"}}
    assert stamped == {table: set(columns) for table, columns in cp.STAMPED.items()}
    for table, columns in stamped.items():
        assert columns <= cp._rewritten(table, {}, None), table


def test_the_job_kinds_left_behind_are_the_ones_whose_bytes_stay_at_the_source() -> None:
    assert set(cp.LEFT_JOB_KINDS) == {transfer_jobs.KIND, scip_jobs.KIND, paths_jobs.KIND}
    assert "kind <> ALL($2)" in cp.where("jobs")
    # Every table whose rows hang off a job stays or goes with it.
    children = {t for t, body in _pg_org_tables().items() if "REFERENCES loom.jobs" in body}
    assert children == set(cp._JOB_CHILDREN)
    for child in children:
        assert cp.where(child).startswith("org = ANY($1) AND (org, job_id) IN")
    assert cp.where("tasks") == "org = ANY($1)"


def test_the_tables_whose_rows_name_a_bucket_object_are_the_ones_that_can() -> None:
    named = {t for t, body in _pg_org_tables().items() if re.search(r"^\s*location ", body, re.M)}
    assert named == set(absorb_objects.PG_TABLES)


class _Objects:
    """A source Postgres whose catalog, uploads and offloads each name one object of acme,
    each under a deployment root of its own."""

    ROOTS = {
        "document_catalog": "s3://team/loom",
        "document_uploaders": "s3://gone/loom",
        "context_offloads": "s3://old/loom",
    }

    def __init__(self) -> None:
        self.sql: list[str] = []

    def _named(self, sql: str) -> list[str]:
        return [t for t in absorb_objects.PG_TABLES if move_pg._qualified(t) in sql]

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sql.append(sql)
        rows = []
        for t in self._named(sql):
            kind = absorb_objects.PG_TABLES[t]
            uri = f"{self.ROOTS[t]}{kind}/acme/docs/{t}/w1"
            rows.append({"location": uri, "kind": kind, "root": self.ROOTS[t] + kind})
        if "UNION" in sql:
            return rows
        return [{"root": r["root"], "n": 1, "sample": r["location"]} for r in rows]


async def test_an_upload_record_s_object_is_counted_and_neither_copied_nor_read() -> None:
    """An upload record keeps naming its upload's object after the source's bucket walk
    deleted it: the copy takes the objects the catalog and the offloads name, the probe
    reads one of theirs under each root, and the refusals count the upload's row and its
    root."""
    src = _Objects()
    located = await cp._located(src, ["acme"])
    assert located == [
        ("s3://old/loom-offloads/acme/docs/context_offloads/w1", "-offloads"),
        ("s3://team/loom/acme/docs/document_catalog/w1", ""),
    ]
    count, roots = await cp.bucket_objects(src, ["acme"])
    assert count == 3
    assert roots == {
        "s3://team/loom": "s3://team/loom/acme/docs/document_catalog/w1",
        "s3://gone/loom": "",
        "s3://old/loom": "s3://old/loom-offloads/acme/docs/context_offloads/w1",
    }


def test_the_state_this_deployment_s_workers_write_is_carried_over_by_its_key() -> None:
    tables = _pg_org_tables()
    for table, key in cp.WORKER_STATE.items():
        assert table in cp.CARRIED
        assert re.search(rf"PRIMARY KEY \({', '.join(key)}\)", tables[table]), table


async def test_what_finds_an_earlier_copy_reads_no_state_this_deployment_s_workers_write() -> None:
    asked: list[str] = []

    class Conn:
        async def fetchval(self, sql: str, *args: object) -> int:
            asked.append(sql)
            return 0

    assert await cp.held(Conn(), ["acme"]) == {}
    assert len(asked) == len(cp.CARRIED - cp.WORKER_STATE.keys())
    assert not [sql for sql in asked for table in cp.WORKER_STATE if f'"{table}"' in sql]
    assert [sql for sql in asked if '"namespaces"' in sql]  # the names are quoted so


def test_every_sealed_carried_column_is_sealed_again() -> None:
    """The Postgres registry's sealed columns, and those of the ClickHouse registry's tables
    the Postgres authority holds in Postgres, each a column of its carried table there."""
    sealed = cp.sealed_columns()
    in_pg = {c.table.removeprefix("loom.") for c in STORED_PG}
    in_ch = {c.table.removeprefix("loom.") for c in STORED if not c.path}
    assert set(sealed) == (in_pg | in_ch) & cp.CARRIED
    # A value sealed at a JSON path inside a column is not sealed again: no carried table
    # holds one, or the copy would land it sealed under the source's root. An undecided held
    # write's signing key identity, sealed at a path the registries leave out
    # (`pg_held.SIGNING_COLUMN`), refuses the copy instead (`OWED`).
    at_path = {c.table for c in (*STORED_PG, *STORED) if c.path}
    assert not {t.removeprefix("loom.") for t in at_path} & cp.CARRIED
    assert set(sealed) == {
        "org_oidc_connections",
        "code_repos",
        "knowledge_sources",
        "knowledge_source_push",
    }
    bodies = _pg_org_tables()
    for table, columns in sealed.items():
        for column in columns:
            assert re.search(rf"^\s*{column} ", bodies[table], re.M), f"{table}.{column}"
    assert sealed["org_oidc_connections"] == {
        "client_secret_sealed": "org_oidc_connections.client_secret"
    }
    assert sealed["knowledge_sources"] == {
        "credential_enc": "knowledge_sources.credential",
        "secret_enc": "knowledge_sources.secret",
        "approval_enc": "knowledge_crawl.approval",
    }
    # cleared, as the ClickHouse copy clears it: the source is approved again here
    assert ("knowledge_sources", "approval_enc") in cc.CLEARED


def test_a_bot_lands_under_a_name_no_other_org_holds_here_and_never_with_platform_admin() -> None:
    assert cp.where(cc.BOTS) == "org = ANY($1) AND NOT platform_admin AND name <> ALL($2)"
    assert cp._args(cc.BOTS, ["globex"], ["deployer"]) == (["globex"], ["deployer"])
    assert cp._args(cc.BOTS, ["globex"]) == (["globex"], [])  # the plan's and held's reads
    assert cp._tally_sql(cp.PgTable(cc.BOTS, False, ("org", "name"), False), set()).endswith(
        "WHERE org = ANY($1) AND NOT platform_admin AND name <> ALL($2)"
    )


async def test_the_names_held_here_are_other_orgs_bots() -> None:
    class Here:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            assert sql == (
                'SELECT DISTINCT name FROM "loom"."machine_identities" WHERE org <> ALL($1)'
            )
            assert args == (["globex"],)
            return [{"name": "deployer"}]

    assert await cp.held_bots(Here(), ["globex"]) == ["deployer"]


async def test_each_org_whose_repositories_landed_is_marked_changed_here() -> None:
    """The source's change seqs mean nothing here: a process whose cursor is past them
    would never read the copied repositories."""

    class Here:
        def __init__(self) -> None:
            self.sent: list[tuple[str, tuple[Any, ...]]] = []

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            assert "FROM loom.code_repos WHERE org = ANY($1)" in sql and args == (["a", "b"],)
            return [{"org": "a"}]

        async def execute(self, sql: str, *args: Any) -> None:
            self.sent.append((sql, args))

    here = Here()
    await cp._rebuild(here, ["a", "b"])
    lock, mark = here.sent
    assert "pg_advisory_xact_lock" in lock[0]
    assert "nextval('loom.code_repos_change_seq')" in mark[0] and mark[1] == (["a"],)


async def test_the_security_mirror_owed_counts_every_org_and_the_rest_the_absorbed() -> None:
    """An org whose first namespace the source's ClickHouse has not received is not in the
    absorb's list: its mirror delivery still holds the last pass back."""

    class Source:
        def __init__(self) -> None:
            self.asked: dict[str, str] = {}

        async def fetchval(self, sql: str, *args: Any) -> int:
            table = sql.split('"loom".', 1)[1].split()[0].strip('"')
            self.asked[table] = sql
            # Each statement is sent the arguments it reads and no more, as Postgres asks.
            assert args == (() if "$1" not in sql else (["globex"],))
            return 2 if table == "mirror_deliveries" else 0

    src = Source()
    assert await cp.owed(src, ["globex"]) == {
        "security mirror rows not yet in its ClickHouse (mirror_deliveries)": 2
    }
    assert "WHERE true AND true" in src.asked["mirror_deliveries"]
    assert all(
        "org = ANY($1)" in sql for table, sql in src.asked.items() if table != "mirror_deliveries"
    )


async def test_a_held_write_refuses_the_last_pass_and_a_decided_one_is_carried() -> None:
    """Only the source's workers decide a held write, so one still held refuses the copy
    (`OWED`); a decided one is carried with its verdict, so `memory.held_status` answers for
    it here."""

    class Source:
        def __init__(self) -> None:
            self.asked = ""

        async def fetchval(self, sql: str, *args: Any) -> int:
            if '"loom"."memory_held_writes"' not in sql:
                return 0
            self.asked = sql
            return 1

    src = Source()
    assert await cp.owed(src, ["acme"]) == {
        "writes held for their admission (memory_held_writes)": 1
    }
    assert src.asked.endswith("WHERE org = ANY($1) AND verdict = 'held'")
    assert "memory_held_writes" in cp.CARRIED


async def test_the_orgs_of_a_postgres_source_are_its_postgres_namespaces() -> None:
    class Source:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            assert sql.startswith("SELECT DISTINCT org FROM loom.namespaces")
            assert args == (["", "-", "*"],)
            return [{"org": "acme"}, {"org": "globex"}]

    assert await cp.source_orgs(Source()) == ["acme", "globex"]


def test_a_source_that_owes_its_clickhouse_says_how_to_drain_it() -> None:
    text = cp.owed_text({"revisions not yet in its ClickHouse (memory_deliveries)": 3})
    assert "3 revisions not yet in its ClickHouse" in text
    assert "workers alone" in text


class _Rows:
    """A source Postgres for the resealing copy: its rows, and what the target took."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.copied: list[tuple[Any, ...]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return self.rows

    async def copy_records_to_table(self, table: str, **kw: Any) -> None:
        self.copied.extend(kw["records"])


@pytest.mark.parametrize("secret", [True, False])
async def test_a_sign_in_connection_whose_secret_cannot_be_sealed_again_lands_disabled(
    secret: bool,
) -> None:
    table = cp.PgTable(
        "org_oidc_connections", False, ("org", "client_secret_sealed", "enabled"), False
    )
    src = _Rows([{"org": "globex", "client_secret_sealed": "sealed-there", "enabled": True}])
    reseal = (lambda purpose, enc: f"sealed-here:{enc}") if secret else None
    n = await cp._copy_resealed(
        src, src, table, ["globex"], cp.sealed_columns()["org_oidc_connections"], reseal
    )
    assert n == 1
    expected = ("globex", "sealed-here:sealed-there", True) if secret else ("globex", "", False)
    assert src.copied == [expected]


async def test_a_value_the_given_root_does_not_open_refuses_the_copy() -> None:
    table = cp.PgTable("org_oidc_connections", False, ("org", "client_secret_sealed"), False)
    src = _Rows([{"org": "globex", "client_secret_sealed": "sealed-there"}])
    with pytest.raises(move_ch.MoveRefused, match="does not open"):
        await cp._copy_resealed(
            src, src, table, ["globex"], {"client_secret_sealed": "p"}, lambda p, e: None
        )


async def test_a_connection_without_a_secret_lands_as_it_was() -> None:
    table = cp.PgTable(
        "org_oidc_connections", False, ("org", "client_secret_sealed", "enabled"), False
    )
    src = _Rows([{"org": "globex", "client_secret_sealed": "", "enabled": True}])
    sealed = cp.sealed_columns()["org_oidc_connections"]
    assert await cp._copy_resealed(src, src, table, ["globex"], sealed, None) == 1
    assert src.copied == [("globex", "", True)]


@pytest.mark.parametrize("secret", [True, False])
async def test_a_document_source_lands_resealed_with_its_crawl_approval_cleared(
    secret: bool,
) -> None:
    cols = ("org", "credential_enc", "secret_enc", "approval_enc", "url")
    table = cp.PgTable("knowledge_sources", False, cols, False)
    src = _Rows(
        [
            {
                "org": "globex",
                "credential_enc": "cred-there",
                "secret_enc": "",
                "approval_enc": "approval-there",
                "url": "https://docs.example.com",
            }
        ]
    )
    reseal = (lambda purpose, enc: f"here:{purpose}:{enc}") if secret else None
    sealed = cp.sealed_columns()["knowledge_sources"]
    assert await cp._copy_resealed(src, src, table, ["globex"], sealed, reseal) == 1
    cred = "here:knowledge_sources.credential:cred-there" if secret else ""
    assert src.copied == [("globex", cred, "", "", "https://docs.example.com")]


def test_the_postgres_copy_runs_once_before_the_first_identity_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    names = ("memory", "tasks", "document_blobs", "blob_uploads", "namespaces", "org_directory")
    tables = {n: object() for n in names}
    monkeypatch.setattr(move_ch, "connect", lambda endpoint: FakeClient())
    monkeypatch.setattr(cc, "org_tables", lambda client, db: tables)
    monkeypatch.setattr(move_ch, "check_columns", lambda source, target, alias: [])
    monkeypatch.setattr(cc, "recorded", lambda client, db, absorb_id: {})
    monkeypatch.setattr(cc, "sealed_columns", dict)
    monkeypatch.setattr(move_ch, "appended_tables", lambda client, db: frozenset())

    class Unit:
        def __init__(self, a: Any, src: Any, dst: Any, st: Any, t: Any, sealed: Any) -> None:
            self.name = next(n for n, v in tables.items() if v is t)

        def absorb(self, done: Any, tr: Any) -> None:
            seen.append(self.name)

    monkeypatch.setattr(cc, "_Unit", Unit)
    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")

    def run(final: bool, after_copy: frozenset[str] = frozenset()) -> list[str]:
        seen.clear()
        a = cc.Absorb(endpoint, endpoint, ["globex"], "r", "absorb:d:globex", None, final=final)
        a.commit = lambda: seen.append("postgres")
        a.after_copy = after_copy
        a.progress = lambda line: None
        cc.absorb_all(a)
        return list(seen)

    identity = ["namespaces", "org_directory"]
    content = ["blob_uploads", "document_blobs", "memory", "tasks"]
    assert run(True) == [*content, "postgres", *identity]
    # A pass while the source serves copies neither the identity tables nor Postgres.
    assert run(False) == content
    # The originals' rows land after the Postgres copy, whose catalog names them, and in
    # the last pass alone: this deployment's blob GC deletes a bytes row no catalog row
    # names. The identity tables land first, right after the copy that admits the orgs.
    late = frozenset(absorb_objects.CH_TABLES)
    assert run(True, late) == ["memory", "tasks", "postgres", *identity, *sorted(late)]
    assert run(False, late) == ["memory", "tasks"]


def test_the_units_after_the_postgres_copy_take_the_absorb_as_committed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Postgres side's copy marks the absorb committed once it returns, so every unit
    after it in the pass takes the path that deletes no row of the orgs here."""
    tables = {n: object() for n in ("memory", "namespaces")}
    monkeypatch.setattr(move_ch, "connect", lambda endpoint: FakeClient())
    monkeypatch.setattr(cc, "org_tables", lambda client, db: tables)
    monkeypatch.setattr(move_ch, "check_columns", lambda source, target, alias: [])
    monkeypatch.setattr(cc, "recorded", lambda client, db, absorb_id: {})
    monkeypatch.setattr(cc, "sealed_columns", dict)
    monkeypatch.setattr(move_ch, "appended_tables", lambda client, db: frozenset())
    seen: list[tuple[str, bool]] = []

    class Unit:
        def __init__(self, a: Any, src: Any, dst: Any, st: Any, t: Any, sealed: Any) -> None:
            self.a, self.name = a, next(n for n, v in tables.items() if v is t)

        def absorb(self, done: Any, tr: Any) -> None:
            seen.append((self.name, self.a.committed))

    async def absorb_postgres(*args: Any, **kw: Any) -> SimpleNamespace:
        return SimpleNamespace(copied_before=True, rows=3)

    monkeypatch.setattr(cc, "_Unit", Unit)
    monkeypatch.setattr(cp, "absorb_postgres", absorb_postgres)
    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    a = cc.Absorb(endpoint, endpoint, ["globex"], "r", "absorb:d:globex", None, final=True)
    side = instance_absorb._PgSide("postgres://loom@there/loom", None, "postgres://here/loom")
    a.commit = lambda: side.copy(a, None)
    a.progress = lambda line: None
    cc.absorb_all(a)
    assert seen == [("memory", False), ("namespaces", True)]


@pytest.mark.parametrize("postgres", [False, True])
def test_a_pass_under_the_postgres_authority_lands_the_originals_after_its_copy(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    from server.cli import instance_absorb as ia

    seen: list[Any] = []
    monkeypatch.setattr(ia, "_record_move", lambda client, db, row, say: None)
    monkeypatch.setattr(ia._Landing, "_track_orgs", lambda self, done, committed, say: None)
    # The check of the source before the commit and the landing has a case of its own.
    monkeypatch.setattr(ia._Landing, "refuse_taken_meanwhile", lambda self: None)
    monkeypatch.setattr(absorb_objects, "here", lambda: None)
    monkeypatch.setattr(cc, "absorb_all", lambda a: seen.append(a) or cc.AbsorbReport())
    monkeypatch.setattr(
        cc, "absorb_telemetry", lambda a, roll_ups: seen.append(("sli", roll_ups)) or None
    )
    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    checked = ia._Checked(
        (FakeClient(), endpoint),
        (FakeClient(), endpoint),
        object() if postgres else None,  # type: ignore[arg-type]
        "d",
        ["globex"],
        ia._Telemetry("team_telemetry", "loom_telemetry"),
    )
    landing = ia._Landing(checked, ["globex"], "absorb:d:globex", None, object())  # type: ignore[arg-type]
    request = ia.Request(clickhouse="http://source:8123", live=True, dry_run=False)
    lines: list[str] = []
    landing.run(request, {}, {}, lines.append, lambda: False)
    # The SLI roll-up first, in a pass while the source serves too.
    sli, a = seen
    assert sli == ("sli", ("team_telemetry", "loom_telemetry"))
    assert a.after_copy == (frozenset(absorb_objects.CH_TABLES) if postgres else frozenset())
    # Run before the identity tables: the Postgres copy, or with ClickHouse alone the copy
    # of the orgs' token revocations.
    assert a.commit is not None
    waits = "Postgres, the originals' rows, accounts" if postgres else "accounts"
    held = "bots, grants and sign-in links wait for the last run, with the source stopped"
    assert lines[-1] == f"  {waits}, {held}"
    if not postgres:
        from server.cli import absorb_revocations

        monkeypatch.setattr(absorb_revocations, "carry_ch", lambda *args: 2)
        a.commit()
        assert lines[-1] == "  ✓ revoked_tokens: 2 revocation(s) of the orgs and their bots"


@pytest.mark.parametrize("postgres", [False, True])
def test_the_plan_of_a_pass_while_the_source_serves_marks_what_waits_for_the_last_run(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    from server.cli import instance_absorb as ia

    names = ("memory", "document_blobs", "namespaces")
    sli = "team_telemetry"
    monkeypatch.setattr(
        cc,
        "org_tables",
        lambda client, db: {"sli_minute": None} if db == sli else dict.fromkeys(names),
    )
    monkeypatch.setattr(cc, "org_tally", lambda client, db, table, orgs, part: (2, 0))
    monkeypatch.setattr(cc, "sealed_columns", dict)
    monkeypatch.setattr(move_ch, "appended_tables", lambda client, db: frozenset())
    lines: list[str] = []
    request = ia.Request(clickhouse="http://source:8123", live=True, source_root="root")
    source = move_ch.Endpoint("team", "loom", lambda: None, "server")
    ia._plan(None, source, ["globex"], request, False, lines.append, sli=sli, postgres=postgres)
    last = " (with the last run)"
    accounts = f"  namespaces: 2 rows{last}"
    if postgres:  # the originals land after the accounts, the Postgres copy before both
        expected = ["  memory: 2 rows", accounts, f"  document_blobs: 2 rows{last}"]
    else:
        expected = ["  document_blobs: 2 rows", "  memory: 2 rows", accounts]
    # The SLI roll-up first, under its alias, in every pass.
    assert lines[1:6] == ["  loom_telemetry.sli_minute: 2 rows", *expected, "  8 rows in all"]
    # A later pass replaces the orgs' rows in each unit it copies again, a token's included.
    assert lines[-2:] == [
        "  until the last run lands, use no token for these orgs here: each pass replaces",
        "  their rows in the partitions it copies again, rows such a token wrote included",
    ]
    lines.clear()
    stopped = ia.Request(clickhouse="http://source:8123", source_root="root")
    ia._plan(None, source, ["globex"], stopped, False, lines.append, sli=sli, postgres=postgres)
    assert not any("use no token" in line for line in lines)


class _StepsConn:
    """A Postgres connection that answers the first boot's step records: the steps passed,
    and whether the thread and saved-message copies ended."""

    def __init__(self, passed: set[str], threads: bool, saved: bool) -> None:
        self.passed, self.threads, self.saved = passed, threads, saved

    async def fetch(self, sql: str, steps: list[str]) -> list[dict[str, str]]:
        return [{"step": s} for s in steps if s in self.passed]

    async def fetchval(self, sql: str) -> bool:
        return self.threads if "threads_backfill" in sql else self.saved


def test_the_first_boot_s_open_steps_are_read_on_the_postgres_named() -> None:
    """An absorb reads the source's step records on its connection, not this deployment's
    pool: every step passed and both copies ended is none open, and each one missing is
    named in the order the boot runs them."""
    import asyncio

    from server import boot
    from server.cli._ch import open_mode_steps
    from server.knowledge.app import saved_boot, threads_boot

    steps = list(boot.MODE_STEPS)
    done = _StepsConn(set(steps), threads=True, saved=True)
    assert asyncio.run(open_mode_steps(done)) == []
    half = _StepsConn(set(steps[1:]), threads=False, saved=False)
    assert asyncio.run(open_mode_steps(half)) == [steps[0], threads_boot.STEP, saved_boot.STEP]


@pytest.mark.parametrize("sealed", [False, True])
def test_an_absorb_reads_each_side_s_first_boot_steps_on_that_side_s_postgres(
    sealed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source's open steps and seal mark come from the source's DSN and this
    deployment's open steps from its own, so the refusal names the side whose step is open;
    this deployment's mark is not read."""
    from server import boot
    from server.cli import move_pg
    from server.core.content_keys import SEALED_MARK

    steps = list(boot.MODE_STEPS)
    there, here = "postgres://loom@there/loom", "postgres://here/loom"
    conns = {
        there: _StepsConn(set(steps[1:]), threads=True, saved=True),
        here: _StepsConn(set(steps), threads=False, saved=True),
    }

    class _Closing:
        def __init__(self, dsn: str) -> None:
            self.dsn, self.conn = dsn, conns[dsn]

        async def fetch(self, sql: str, steps: list[str]) -> list[dict[str, str]]:
            return await self.conn.fetch(sql, steps)

        async def fetchval(self, sql: str) -> bool:
            if sql == SEALED_MARK:
                assert self.dsn == there, "this deployment's seal mark was read"
                return sealed
            return await self.conn.fetchval(sql)

        async def close(self) -> None:
            pass

    async def connect(dsn: str, password: str | None = None) -> _Closing:
        return _Closing(dsn)

    monkeypatch.setattr(move_pg, "connect", connect)
    side = instance_absorb._PgSide(there, None, here)
    assert side.mode_state() == ([steps[0]], ["threads_copied"], sealed)


@pytest.mark.parametrize(
    ("there", "here", "words"),
    [
        (
            ["heads_copied:records"],
            [],
            "the source's Postgres-mode step heads_copied:records has not passed: start a "
            "server on the source and wait until it serves",
        ),
        (
            [],
            ["threads_copied"],
            "this deployment's Postgres-mode step threads_copied has not passed: run this "
            "build's `loom migrate` here",
        ),
    ],
    ids=["source", "here"],
)
def test_an_absorb_refuses_while_a_first_boot_step_is_open_on_either_side(
    there: list[str], here: list[str], words: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the copy carries the source's Postgres rows as its
    one-time steps left them, a record head half built say, and this deployment ran its own
    once: the absorb refuses before it reads the orgs while a step is open on either side.
    The source's Postgres was checked against its ClickHouse before, and the source's
    stores against moves and absorbs that took it away."""
    from server.settings import settings

    def unread(*args: object) -> list[str]:
        raise AssertionError("the orgs were read before the steps were checked")

    clients: list[FakeClient] = []
    asked: list[tuple[object, ...]] = []
    monkeypatch.setattr(instance_absorb, "_refuse_this_deployment", lambda request: True)
    monkeypatch.setattr(move_ch, "connect", opening(clients))
    monkeypatch.setattr(move_ch, "refuse_rebuilding", lambda client, database: None)
    monkeypatch.setattr(instance_absorb, "_source_deployment", lambda *a: ("postgres", "d1"))
    monkeypatch.setattr(instance_absorb, "_check_here_version", lambda *args: None)
    monkeypatch.setattr(instance_absorb, "_check_source_version", lambda *args: None)
    monkeypatch.setattr(instance_absorb, "_refuse_other_postgres", lambda *a: asked.append(a))
    monkeypatch.setattr(instance_absorb, "_refuse_moved_away", lambda *a: asked.append(a))
    monkeypatch.setattr(instance_absorb, "_held_there", unread)
    monkeypatch.setattr(instance_absorb._PgSide, "mode_state", lambda self: (there, here, True))
    request = instance_absorb.Request(
        clickhouse="https://team-a:8443/loom", postgres="postgres://loom@team-a/loom"
    )
    with pytest.raises(instance_absorb.AbsorbRefused, match=re.escape(words)):
        instance_absorb.source_orgs(request)
    src, dst = clients
    moved, (src_pg, database, side) = asked
    assert (src_pg, database, type(side)) == (src, "loom", instance_absorb._PgSide)
    assert moved == (src, "loom", dst, settings.ch_database)


def test_a_source_moved_away_is_held_for_the_pass_before_the_checks_it_would_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stores a deployment move left, or a source another deployment took whole, are
    refused right after this deployment's own version check, before the checks such a
    source fails for that reason: they stay at the build and type they were left at, so
    the source's version, authority and Postgres checks would ask for an upgrade, a move
    or a server start that its fence refuses. The refusal waits in `_Checked.moved_away`
    for the pass, which names what its absorb left here; reading the orgs does not raise
    it. Fails when a later check refuses first, or `_checked` raises it without the key."""

    def unchecked(*args: object) -> None:
        raise AssertionError("a check the moved-away source fails ran")

    moved = instance_absorb._Taken(
        "the source moved to b", "Absorb from the stores it moved to", at=_TAKEN_AT
    )

    def moved_away(*args: object) -> None:
        raise moved

    monkeypatch.setattr(instance_absorb, "_refuse_this_deployment", lambda request: True)
    monkeypatch.setattr(move_ch, "connect", lambda endpoint: FakeClient())
    monkeypatch.setattr(move_ch, "refuse_rebuilding", unchecked)
    monkeypatch.setattr(instance_absorb, "_source_deployment", lambda *a: ("clickhouse", "d1"))
    monkeypatch.setattr(instance_absorb, "_check_here_version", lambda *args: None)
    monkeypatch.setattr(instance_absorb, "_check_source_version", unchecked)
    monkeypatch.setattr(instance_absorb, "_source_checks", unchecked)
    monkeypatch.setattr(instance_absorb, "_refuse_other_postgres", unchecked)
    monkeypatch.setattr(instance_absorb, "_refuse_moved_away", moved_away)
    monkeypatch.setattr(instance_absorb, "_check_mode_steps", unchecked)
    monkeypatch.setattr(instance_absorb, "_check_roll_ups", unchecked)
    monkeypatch.setattr(instance_absorb, "_held_there", lambda *args: ["acme"])
    request = instance_absorb.Request(
        clickhouse="https://team-a:8443/loom", postgres="postgres://loom@team-a/loom"
    )
    checked = instance_absorb._checked(request, print)
    assert (checked.moved_away, checked.held_there) == (moved, ["acme"])
    assert instance_absorb.source_orgs(request) == ["acme"]

    # A Postgres the move left behind may be gone: the moved-away refusal stands alone.
    def gone(*args: object) -> list[str]:
        raise instance_absorb.AbsorbRefused("the source's Postgres could not be reached")

    monkeypatch.setattr(instance_absorb, "_held_there", gone)
    with pytest.raises(instance_absorb.AbsorbRefused) as refused:
        instance_absorb._checked(request, print)
    assert refused.value is moved


@pytest.mark.parametrize(("sealed", "refused"), [(False, True), (True, False)])
def test_an_absorb_refuses_a_source_whose_plain_rows_wait_for_its_seal(
    sealed: bool, refused: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source `loom migrate` upgraded but no server of this build booted holds memory rows
    stored plain, which a boot seals once. Copied plain, they stay plain once this
    deployment's boot has sealed, which may come between two passes, and a source sealed
    after a pass no longer matches the copy: the absorb refuses before it reads the orgs,
    whatever this deployment's mark, naming a boot on the source."""

    class Past(Exception):
        pass

    def past(*args: object) -> object:
        raise Past

    monkeypatch.setattr(instance_absorb, "_refuse_this_deployment", lambda request: True)
    monkeypatch.setattr(move_ch, "connect", lambda endpoint: FakeClient())
    monkeypatch.setattr(move_ch, "refuse_rebuilding", lambda client, database: None)
    monkeypatch.setattr(instance_absorb, "_source_deployment", lambda *a: ("postgres", "d1"))
    monkeypatch.setattr(instance_absorb, "_check_here_version", lambda *args: None)
    monkeypatch.setattr(instance_absorb, "_check_source_version", lambda *args: None)
    monkeypatch.setattr(instance_absorb, "_refuse_other_postgres", lambda *args: None)
    monkeypatch.setattr(instance_absorb, "_refuse_moved_away", lambda *args: None)
    monkeypatch.setattr(instance_absorb, "_check_roll_ups", past)
    monkeypatch.setattr(instance_absorb._PgSide, "mode_state", lambda self: ([], [], sealed))
    request = instance_absorb.Request(
        clickhouse="https://team-a:8443/loom", postgres="postgres://loom@team-a/loom"
    )
    if refused:
        with pytest.raises(
            instance_absorb.AbsorbRefused,
            match=re.escape("start a server on the source and wait until it serves"),
        ):
            instance_absorb.source_orgs(request)
    else:
        with pytest.raises(Past):
            instance_absorb.source_orgs(request)


@pytest.mark.parametrize(
    "held",
    [("d1", 3), ("d2", 3), ("d1", 2), ("", 0)],
    ids=["same", "another deployment", "another epoch", "none"],
)
def test_an_absorb_refuses_a_source_postgres_its_clickhouse_does_not_name(
    held: tuple[str, int],
) -> None:
    """The source's Postgres records the deployment and epoch its ClickHouse does, as a
    boot checks that pair: another deployment's Postgres, or one a move of the Postgres
    alone left behind, holds heads its servers no longer write beside these rows."""

    class Source:
        def query(self, sql: str, **_: Any) -> Any:
            assert "`loom`.storage_authority FINAL" in sql
            return type("Result", (), {"result_rows": [("d1", 3)]})

    class Side:
        def deployment(self) -> tuple[str, int]:
            return held

    if held == ("d1", 3):
        instance_absorb._refuse_other_postgres(Source(), "loom", Side())  # type: ignore[arg-type]
        return
    left = ": a move of the Postgres alone leaves the Postgres it moved from at the epoch before"
    with pytest.raises(instance_absorb.AbsorbRefused) as refused:
        instance_absorb._refuse_other_postgres(Source(), "loom", Side())  # type: ignore[arg-type]
    assert str(refused.value) == (
        f"the source's Postgres records deployment {held[0] or 'none'} epoch {held[1]}, "
        f"its ClickHouse deployment d1 epoch 3{left if held == ('d1', 2) else ''}; name the "
        "Postgres the source's servers use now"
    )


@pytest.mark.parametrize("row", [{"deployment_id": "d1", "epoch": 3}, None])
def test_the_source_postgres_deployment_is_read_on_the_postgres_named(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None
) -> None:
    """`_PgSide.deployment` reads `loom.authority` on the source's DSN, not this
    deployment's; one that records none reads as no deployment."""
    from server.cli import move_pg

    there, here = "postgres://loom@there/loom", "postgres://here/loom"

    class Conn:
        def __init__(self, dsn: str) -> None:
            self.dsn = dsn

        async def fetchrow(self, sql: str) -> dict[str, Any] | None:
            assert sql == "SELECT deployment_id, epoch FROM loom.authority"
            assert self.dsn == there, "this deployment's authority was read"
            return row

        async def close(self) -> None:
            pass

    async def connect(dsn: str, password: str | None = None) -> Conn:
        return Conn(dsn)

    monkeypatch.setattr(move_pg, "connect", connect)
    side = instance_absorb._PgSide(there, None, here)
    assert side.deployment() == (("d1", 3) if row else ("", 0))


@pytest.mark.parametrize("fails", ["connect", "work", "close"])
def test_each_postgres_connection_is_closed_whatever_fails(
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """The absorb's two connections, the source's and this deployment's: a second connect
    that fails closes the first, work that fails closes both, and a close that fails still
    closes the other."""
    from server.cli import move_pg

    closed: list[str] = []

    class Conn:
        def __init__(self, dsn: str) -> None:
            self.dsn = dsn

        async def close(self) -> None:
            closed.append(self.dsn)
            if fails == "close" and self.dsn.startswith("postgres://here"):
                raise RuntimeError("close failed")

    async def connect(dsn: str, *, password: str | None = None) -> Conn:
        if fails == "connect" and dsn.startswith("postgres://here"):
            raise OSError("refused")
        return Conn(dsn)

    async def work(conn: Conn, here: Conn) -> int:
        if fails == "work":
            raise ValueError("work failed")
        return 1

    monkeypatch.setattr(move_pg, "connect", connect)
    side = instance_absorb._PgSide("postgres://loom@there/loom", None, "postgres://here/loom")
    if fails == "connect":
        with pytest.raises(instance_absorb.AbsorbRefused, match="could not be reached"):
            side._run(work)
        assert closed == ["postgres://loom@there/loom"]
    else:
        failed = (ValueError, "work failed") if fails == "work" else (RuntimeError, "close failed")
        with pytest.raises(failed[0], match=failed[1]):
            side._run(work)
        assert closed == ["postgres://here/loom", "postgres://loom@there/loom"]


def test_the_check_after_the_record_reads_this_postgres_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once its record names the orgs, a pass reads only this deployment's Postgres for their
    rows: a source that stopped answering does not fail the check as this one would."""
    opened: list[str] = []

    class Conn:
        async def close(self) -> None:
            opened.append("closed")

    async def connect(dsn: str, *, password: str | None = None) -> Conn:
        if "down" in dsn:
            raise OSError("connection refused")
        opened.append(dsn)
        return Conn()

    async def held(conn: Any, orgs: list[str]) -> dict[str, int]:
        return {"memory_current": 2} if "sandbox" in orgs else {}

    monkeypatch.setattr(move_pg, "connect", connect)
    monkeypatch.setattr(cp, "held", held)
    side = instance_absorb._PgSide("postgres://down/loom", None, "postgres://here/loom")
    side.refuse_held(["acme"])
    with pytest.raises(
        instance_absorb.AbsorbRefused, match=r"holds rows of these orgs \(memory_current 2\)"
    ):
        side.refuse_held(["sandbox"])
    assert opened == ["postgres://here/loom", "closed"] * 2
    down = instance_absorb._PgSide("postgres://there/loom", None, "postgres://down/loom")
    with pytest.raises(instance_absorb.AbsorbRefused, match="this deployment's Postgres could"):
        down.refuse_held(["acme"])


def test_the_check_of_this_deployment_s_version_reads_its_own_postgres_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_check_here_version` runs before the source is judged, so it reads this
    deployment's Postgres ledger and never the source's, which may be one a move left
    behind, or down. An older ledger here is refused. Fails when the check reads both
    sides' ledgers."""
    from server.cli import deployment_version as dv
    from server.core.schema.pg_migrate import migration_files
    from server.core.schema.status import repo_migrations

    files = [f.name for f in migration_files()]
    ledger = list(files)
    read: list[str] = []

    def on_one(dsn: str, password: str | None, whose: str, work: Any) -> list[str]:
        read.append(whose)
        assert (dsn, work) == ("postgresql://here/loom", dv.postgres_ledger)
        return ledger

    monkeypatch.setattr(instance_absorb, "_on_one", on_one)
    monkeypatch.setattr(dv, "clickhouse_ledger", lambda client, database: repo_migrations())
    side = instance_absorb._PgSide("postgresql://source/loom", None, "postgresql://here/loom")
    instance_absorb._check_here_version(object(), "loom", side)
    assert read == ["this deployment's Postgres"]
    ledger = files[:-1]
    with pytest.raises(
        instance_absorb.AbsorbRefused, match="this deployment is not at this command's Loom"
    ):
        instance_absorb._check_here_version(object(), "loom", side)


@pytest.mark.parametrize(
    "error",
    [
        "InvalidCatalogNameError",
        "InvalidPasswordError",
        "InsufficientPrivilegeError",
        "TooManyConnectionsError",
        "CannotConnectNowError",
    ],
    ids=["database-dropped", "login-refused", "connect-revoked", "server-full", "starting"],
)
def test_a_postgres_that_refuses_the_connection_is_refused_as_one_out_of_reach(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    """A source's Postgres that answers but refuses the connection (the database a move
    left behind dropped, the login refused or its CONNECT revoked, the server full or
    starting) refuses as one that cannot be reached, so a moved-away source keeps its own
    refusal (`_checked`). A failure after the connect is raised as it is."""
    import asyncpg

    class Conn:
        async def close(self) -> None:
            pass

    async def refused(dsn: str, password: str | None = None) -> Any:
        raise getattr(asyncpg, error)("no")

    async def opened(dsn: str, password: str | None = None) -> Any:
        return Conn()

    async def read(conn: Any) -> Any:
        raise asyncpg.UndefinedTableError("relation does not exist")

    monkeypatch.setattr(move_pg, "connect", refused)
    with pytest.raises(instance_absorb.AbsorbRefused) as out:
        instance_absorb._on_one("postgresql://pg/loom", None, "the source's Postgres", read)
    assert str(out.value) == f"the source's Postgres refused the connection: {error}"
    monkeypatch.setattr(move_pg, "connect", opened)
    with pytest.raises(asyncpg.UndefinedTableError):
        instance_absorb._on_one("postgresql://pg/loom", None, "the source's Postgres", read)


@pytest.mark.parametrize(("rows", "refused"), [((0, 0), False), ((2, 77), True)])
async def test_a_rerun_reads_a_table_the_earlier_build_did_not_record_as_empty(
    monkeypatch: pytest.MonkeyPatch, rows: tuple[int, int], refused: bool
) -> None:
    """Fails when a rerun of an absorb committed by a build that did not carry a table
    refuses though the source holds no row of it, or passes though it holds rows the copy
    left out."""
    before = cp.Copied(["acme"], [], {"memory": (3, 9)})

    async def tallies(*_a: Any) -> dict[str, tuple[int, int]]:
        return {"memory": (3, 9), "publication_requests": rows}

    monkeypatch.setattr(cp, "source_tallies", tallies)
    names = ["memory", "publication_requests"]
    if refused:
        with pytest.raises(cp.Diverged, match="did not carry.*: publication_requests"):
            await cp._copied_before(None, {}, names, ["acme"], before)
        return
    report = await cp._copied_before(None, {}, names, ["acme"], before)
    assert report.copied_before and report.tables == {"memory": 3}


async def test_a_rerun_names_a_changed_table_before_one_the_copy_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a rerun whose source changed a recorded table and holds rows of one the
    copy left out sends the operator to the earlier build, which refuses the change too."""

    async def tallies(*_a: Any) -> dict[str, tuple[int, int]]:
        return {"memory": (4, 11), "publication_requests": (2, 77)}

    monkeypatch.setattr(cp, "source_tallies", tallies)
    before = cp.Copied(["acme"], [], {"memory": (3, 9)})
    names = ["memory", "publication_requests"]
    with pytest.raises(cp.Diverged, match="changed since.*: memory. The orgs") as refused:
        await cp._copied_before(None, {}, names, ["acme"], before)
    assert "Finish the absorb" not in str(refused.value)
