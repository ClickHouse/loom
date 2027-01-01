"""`loom instance absorb` appends an org's rows to tables that serve other orgs: a table
keyed across orgs would let a copied row replace another org's, so each one is named."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import absorb_objects, instance_absorb, move_ch
from server.cli import consolidate_ch as cc
from server.cli import consolidate_pg as cp
from server.core import absorbs_here, moved_away, org_registry
from server.core.datetimes import as_aware_utc, iso_utc_ms
from server.core.sealed_columns import STORED
from server.identity.store.deployment_moves import MOVE_COLUMNS
from tests.unit._absorb_client import FakeClient, absorb_runner, opening
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl, migration_client


def test_absorb_waits_only_for_selected_orgs_and_stops_on_timeout_or_lost_lease(monkeypatch):
    orgs = ["west", "east"]
    pending = [("west", "one", False), ("east", "two", True)]
    sleeps = []

    class Ledger:
        def query(self, sql, parameters, settings):
            assert "erasure_requests FINAL" in sql and "status != 'completed'" in sql
            assert instance_absorb.LIVE_SESSION_ROWS in sql
            assert parameters == {"orgs": orgs} and settings == cc.FRESH_READS
            return SimpleNamespace(result_rows=pending)

    def pause(delay):
        sleeps.append(delay)
        pending[-1] = ("east", "two", False)

    monkeypatch.setattr(instance_absorb, "time", SimpleNamespace(monotonic=lambda: 1, sleep=pause))
    wait = instance_absorb._wait_for_erasures
    with pytest.raises(instance_absorb.AbsorbRefused, match="stopped"):
        wait(Ledger(), "example", orgs, 5, lambda: True)
    with pytest.raises(instance_absorb.AbsorbRefused, match="have not completed"):
        wait(Ledger(), "example", orgs, 0, lambda: False)
    with pytest.raises(instance_absorb.AbsorbRefused, match="timed out"):
        ticks = iter((1, 3))
        monkeypatch.setattr(instance_absorb.time, "monotonic", lambda: next(ticks))
        wait(Ledger(), "example", orgs, 1, lambda: False)
    monkeypatch.setattr(instance_absorb.time, "monotonic", lambda: 1)
    assert wait(Ledger(), "example", orgs, 5, lambda: False) == {("west", "one"), ("east", "two")}
    assert sleeps == [1.0]


SCHEMA = Path(__file__).resolve().parents[2] / "schemas" / "schema.sql"
# Org tables keyed across orgs whose rows an absorb may still append: why each is safe.
APPENDED_ACROSS_ORGS = {
    "memory_code_link_queue": "a plain MergeTree queue: rows never replace one another",
    "memory_usage_totals": "summed per key with the org's own rows; another org's sum is kept",
    "sso_links": "keyed by email, org and namespace: another org's link is another key",
    "erasure_requests": "keyed by a random id, so a copied request replaces no other org's",
}


def _org_tables() -> dict[str, tuple[str, str]]:
    """Each table of the schema with an `org` column: its engine and sort key."""
    out = {}
    for stmt in re.split(r";\s*\n", SCHEMA.read_text()):
        m = re.search(
            r"CREATE TABLE (?:IF NOT EXISTS )?loom\.`?(\w+)`?\s*\((.*)\)\s*ENGINE\s*=\s*(\w+)",
            stmt,
            re.S,
        )
        if not m or not re.search(r"^\s*`?org`?\s", m.group(2), re.M):
            continue
        # The table's own key, after its ENGINE: a projection's ORDER BY comes before it.
        key = re.search(r"(?:ORDER BY|PRIMARY KEY)\s*\(?\s*([^\n]*)", stmt[m.end() :])
        out[m.group(1)] = (m.group(3), key.group(1) if key else "")
    return out


def test_every_org_table_keyed_across_orgs_is_left_behind_or_named() -> None:
    tables = _org_tables()
    assert len(tables) > 100  # the schema parsed
    across = {
        name
        for name, (engine, key) in tables.items()
        if engine != "KeeperMap"
        and re.split(r"[,\s)]", key.strip().lstrip("("))[0].strip("`") != "org"
    }
    unnamed = across - set(cc.NOT_CARRIED) - {cc.BOTS} - set(APPENDED_ACROSS_ORGS)
    assert not unnamed, (
        "these org tables are keyed across orgs: an absorb's copy could replace another "
        f"org's rows. Leave each behind in NOT_CARRIED or name why appending is safe: {unnamed}"
    )


def test_the_tables_left_behind_and_named_exist() -> None:
    tables = _org_tables()
    named = set(APPENDED_ACROSS_ORGS) | {cc.BOTS} | set(cc.IDENTITY_LAST)
    assert named <= set(tables), named - set(tables)
    own = {"agent_run_claims", "graph_projections", "task_leases", "oauth_state"}
    assert own <= set(cc.NOT_CARRIED)


def test_every_sealed_org_table_is_sealed_again_or_left_behind() -> None:
    org = set(_org_tables())
    sealed = cc.sealed_columns()
    for c in STORED:
        name = c.table.removeprefix("loom.")
        if name not in org or name in cc.NOT_CARRIED:
            continue
        assert sealed[name].columns.get(c.column) == c.purpose, (name, c.column)
        assert not c.path
    assert ("knowledge_sources", "approval_enc") in cc.CLEARED


def test_identity_lands_after_the_content_and_the_originals_after_it_in_order() -> None:
    names = ["namespaces", "memory", "namespace_grants", "agent_runs", "sso_links"]
    got = cc.ordered([*names, "document_blobs", "blob_uploads"], absorb_objects.CH_TABLES)
    assert got == [
        "agent_runs",
        "memory",
        "namespace_grants",
        "sso_links",
        "namespaces",
        "blob_uploads",
        "document_blobs",
    ]
    # Under the ClickHouse authority the originals are content.
    assert cc.ordered([*names, "document_blobs"])[:3] == ["agent_runs", "document_blobs", "memory"]


def _watermarks_across_orgs() -> set[tuple[str, str]]:
    """(table, column) of each refreshable view that appends to a table with an `org`
    column and reads its watermark as `max(column)` of that table with no condition."""
    out = set()
    for stmt in re.split(r";\s*\n", SCHEMA.read_text()):
        target = re.search(r"REFRESH [^\n]* APPEND TO loom\.(\w+)", stmt)
        if not target or target.group(1) not in _org_tables():
            continue
        t = target.group(1)
        for col in re.findall(rf"SELECT max\((\w+)\)\s+FROM loom\.{t}\s*\)", stmt):
            out.add((t, col))
    return out


def _appending_views() -> dict[str, str]:
    """Each refreshable view that appends to a table, of the schema or of the SLI roll-up's
    database, by name: its statement."""
    out = {}
    for stmt in re.split(r";\s*\n", SCHEMA.read_text()):
        m = re.search(
            r"CREATE MATERIALIZED VIEW (?:IF NOT EXISTS )?(loom(?:_telemetry)?\.\w+)\s+"
            r"REFRESH [^\n]* APPEND TO",
            stmt,
        )
        if m:
            out[m.group(1)] = stmt
    return out


def _columns(table: str) -> set[str]:
    m = re.search(
        rf"CREATE TABLE (?:IF NOT EXISTS )?loom\.{table}\s*\((.*?)\n\)\s*\nENGINE",
        SCHEMA.read_text(),
        re.S,
    )
    assert m, table
    return set(re.findall(r"^\s*`(\w+)`", m.group(1), re.M))


def _ledgers_folded_past_intake() -> set[tuple[str, str]]:
    """(table, `ingested_at`) of each table with an `org` column a view folds past a mark
    of when this deployment took its rows."""
    out = set()
    for stmt in _appending_views().values():
        if "ingested_at > " in stmt:
            for t in set(re.findall(r"FROM loom\.(\w+)", stmt)) & set(_org_tables()):
                if "ingested_at" in _columns(t):
                    out.add((t, "ingested_at"))
    return out


def test_a_watermark_read_across_orgs_is_reset_on_every_row_an_absorb_copies() -> None:
    # memory_doc_stats and the other roll-ups keep theirs in a sentinel row of org '',
    # which no absorb copies.
    assert _watermarks_across_orgs() | _ledgers_folded_past_intake() == set(cc.RESET)
    assert ("memory_exposure_breadth_hourly", "ts_hwm") in cc.RESET


def test_a_last_pass_waits_on_the_mark_of_each_roll_up_that_sums_the_ledger() -> None:
    """`move_ch.settle_ledger` reads a mark for each view that folds the ledger past one,
    in the table the view appends to, under the floor its view folds past."""
    views = {
        name.split(".")[1]: stmt
        for name, stmt in _appending_views().items()
        if "ingested_at > " in stmt
    }
    marks = move_ch.ledger_marks("loom", "loom_telemetry")
    assert set(views) == set(marks)
    for name, stmt in views.items():
        target = re.search(r"APPEND TO (\w+)\.(\w+)", stmt)
        assert target, name
        mark, floor = marks[name]
        assert f"FROM `{target[1]}`.{target[2]} WHERE " in mark, name
        assert floor in stmt or floor == "toDateTime64(0, 3)", (name, floor)


def test_a_ledger_a_roll_up_sums_past_its_intake_is_taken_at_the_epoch_when_copied() -> None:
    """The cost, spend and SLI roll-ups sum the ledger rows taken since their mark. A
    copied row taken as the source took it is above this deployment's mark when the source
    took it last, and folded here beside the source's roll-up of it, which the absorb
    copies too: taken at the epoch, it is below every mark."""
    folded = _ledgers_folded_past_intake()
    assert folded == {("agent_events", "ingested_at"), ("agent_events_private", "ingested_at")}
    assert {cc.RESET[k] for k in folded} == {"toDateTime64(0, 3)"}
    views = {v for v, stmt in _appending_views().items() if "ingested_at > " in stmt}
    assert views == {
        "loom.agent_cost_rollup_refresh",
        "loom.agent_spend_hourly_refresh",
        "loom_telemetry.sli_minute_refresh",
    }


def test_a_roll_up_folding_past_a_mark_the_source_sets_counts_a_row_folded_twice_once() -> None:
    """A view that folds by a value the source wrote (a memory's version, an exposure's
    time) can fold a copied row here beside the roll-up of it copied from the source. Each
    keeps distinct sets, maxima or a row's latest version, which a second fold leaves as
    they were; a sum or a count would count the row twice, so a summing view folds past
    `ingested_at`, which a copy resets."""
    others = {v: s for v, s in _appending_views().items() if "ingested_at > " not in s}
    assert len(others) >= 5
    for view, stmt in others.items():
        body = stmt.replace("HAVING count() > 0", "")  # a guard against an empty fold
        assert not re.findall(r"\b(?:sum|count|avg|quantile)\w*\(", body), view


def test_only_a_renamed_directory_retires_the_old_owner_claim() -> None:
    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    a = cc.Absorb(endpoint, endpoint, ["west"], "r", "absorb:d:*", None)
    table = move_ch.Table("org_directory", "ReplacingMergeTree", (), "")
    unit = cc._Unit(a, None, None, table, table, None)
    assert unit.reset == {}
    a.source_org = "acme"
    assert unit.reset["owner_claim_sha256"] == "''"
    assert "NULL" in unit.reset["owner_claim_expires_at"]
    assert "NULL" in unit.reset["owner_claim_opens_at"]
    assert "owner_claim_version" not in unit.reset


def test_a_reset_column_is_set_in_the_copy_and_left_out_of_its_tallies() -> None:
    table = move_ch.Table(
        "memory_exposure_breadth_hourly",
        "AggregatingMergeTree",
        tuple(
            move_ch.Column(n, t, "")
            for n, t in (("hour", "DateTime"), ("org", "String"), ("ts_hwm", "DateTime"))
        ),
        "toYYYYMM(hour)",
    )
    read: list[str] = []

    class Src:
        def query(self, sql: str, **kw: Any) -> Any:
            assert "FROM system.parts" in sql  # the parts a collapsing table is read by
            return argparse.Namespace(result_rows=[("202612_1_1_0",)])

        def raw_stream(self, sql: str, **kw: Any) -> Any:
            read.append(sql)
            assert kw["parameters"]["_part"] == "202612_1_1_0"
            assert kw["settings"]["max_threads"] == 1
            return argparse.Namespace(read=lambda n: b"", close=lambda: None)

    class Dst:
        def raw_insert(self, *, insert_block: Any, **kw: Any) -> Any:
            list(insert_block)
            return argparse.Namespace(written_rows=0)

    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    a = cc.Absorb(endpoint, endpoint, ["globex"], "r", "absorb:d:*", None)
    unit = cc._Unit(a, Src(), Dst(), table, table, None)
    assert unit.rewritten == {"ts_hwm"}
    assert unit._stage("202612", "staging") == 0
    [sql] = read
    assert sql.startswith(
        "SELECT `hour`, `org`, toDateTime(0) AS `ts_hwm` FROM `loom`.`memory_exposure_breadth"
    )
    assert sql.endswith(" AND _part = {_part:String}")


def test_a_filter_joins_the_org_condition() -> None:
    where, params = cc._where(["a", "b"], "202612", ("platform_admin = 0", {"x": 1}))
    assert where == (
        "org IN {orgs:Array(String)} AND platform_admin = 0 AND _partition_id = {p:String}"
    )
    assert params == {"orgs": ["a", "b"], "x": 1, "p": "202612"}


def test_a_value_sealed_under_the_source_root_is_sealed_again_under_this_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source's sealing root opens what it sealed, and the value lands under this
    deployment's sealing root, never its signing root."""
    from server.core import secrets_at_rest as sar
    from server.settings import settings

    source = "source-sealing-0123456789abcdef"
    enc = sar._fernet("code_repos.token", source).encrypt(b"ghp_x").decode()
    monkeypatch.setattr(settings, "jwt_secret", "central-signing-0123456789abcdef")
    monkeypatch.setattr(settings, "sealing_secret", "central-sealing-0123456789abcdef")
    again = sar.sealed_from("code_repos.token", enc, source)
    assert again is not None and again != enc
    assert sar.sealed_root("code_repos.token", again) == "sealing"
    assert sar.unseal("code_repos.token", again) == "ghp_x"
    assert sar.sealed_from("code_repos.token", enc, "another-root-0123456789") is None
    # One purpose's value never opens as another's.
    assert sar.sealed_from("qa_sources.password", enc, source) is None
    # With no sealing root here, nothing is sealed.
    monkeypatch.setattr(settings, "sealing_secret", "")
    with pytest.raises(sar.NoSealingRoot):
        sar.sealed_from("code_repos.token", enc, source)


def test_an_applying_absorb_with_the_source_s_root_refuses_where_nothing_seals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A pass that brings sealed values refuses before it copies a row when this
    deployment has no sealing root; a dry run seals nothing and runs."""
    from server.settings import settings

    root = tmp_path / "source.key"
    root.write_text("source-sealing-0123456789abcdef\n")
    ran: list[bool] = []
    monkeypatch.setattr(instance_absorb, "absorb", lambda r: ran.append(r.dry_run) or _Out())
    monkeypatch.setattr(instance_absorb, "_refuse_this_deployment", lambda r: None)
    monkeypatch.setattr(instance_absorb, "_refuse_before_rollout", lambda: None)
    monkeypatch.setattr(settings, "sealing_secret", "")
    monkeypatch.setattr(settings, "sealing_kms_key", "")
    args = argparse.Namespace(
        from_clickhouse="https://h",
        from_postgres=None,
        orgs=["globex"],
        as_org=None,
        wait_for_erasures=0,
        person_addresses_file=None,
        source_secret_file=root,
        live=True,
        dry_run=False,
        abandon=None,
    )
    with pytest.raises(instance_absorb.AbsorbRefused, match="no sealing root is set"):
        instance_absorb.run_absorb(args)
    assert ran == []
    args.dry_run = True
    instance_absorb.run_absorb(args)
    assert ran == [True]


@dataclasses.dataclass
class _Out:
    landed: bool = False
    orgs: tuple[str, ...] = ()


def instance_absorb_pg() -> object:
    from server.core import pg

    return pg


def test_the_absorb_refuses_a_deployment_it_cannot_write(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    args = argparse.Namespace(
        from_clickhouse="https://h",
        from_postgres=None,
        orgs=[],
        as_org=None,
        wait_for_erasures=0,
        person_addresses_file=None,
        source_secret_file=None,
        live=False,
        dry_run=True,
        abandon=None,
    )
    monkeypatch.setattr(settings, "storage", "chdb")
    with pytest.raises(instance_absorb.AbsorbRefused, match="ClickHouse server"):
        instance_absorb.run_absorb(args)
    monkeypatch.setattr(settings, "storage", "clickhouse")
    # Each side's live memory is read where its authority keeps it.
    monkeypatch.setattr(instance_absorb_pg(), "enabled", lambda: True)
    with pytest.raises(
        instance_absorb.AbsorbRefused,
        match="--from-postgres: this deployment runs on ClickHouse and Postgres",
    ):
        instance_absorb.run_absorb(args)
    monkeypatch.setattr(instance_absorb_pg(), "enabled", lambda: False)
    args.from_postgres = "postgres://team-a/loom"
    with pytest.raises(
        instance_absorb.AbsorbRefused,
        match="--from-postgres: the source runs on ClickHouse and Postgres and this",
    ):
        instance_absorb.run_absorb(args)


@pytest.mark.parametrize(
    ("live", "dry_run", "fleet", "lands"),
    [
        (False, False, True, True),
        (False, False, False, False),
        # Neither lands a bot, so neither reads the fleet.
        (True, False, None, True),
        (False, True, None, True),
    ],
)
def test_a_last_pass_refuses_until_every_replica_runs_the_absorb_migration(
    monkeypatch: pytest.MonkeyPatch, live: bool, dry_run: bool, fleet: bool | None, lands: bool
) -> None:
    """The last pass lands the orgs' bots with their flags, which a build before them leaves
    out of a bot's tokens: it refuses until the rollout ends, as `instance.absorb` answers
    503 and its worker holds a transfer (`absorb_ready`); an unread fleet refuses too. The
    fleet is read without enrolling the process, which may enroll once, for the announce
    after a landing."""
    from server.auth import machines
    from server.cli import _ch
    from server.core import ch as ch_core
    from server.identity.app.instance_transfers import ABSORB_MIGRATION
    from server.insights.app import provider_command
    from server.settings import settings

    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(instance_absorb_pg(), "enabled", lambda: False)
    asked: list[int] = []

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        assert fleet is not None, "a pass that lands no bot read the fleet"
        return fleet

    async def connected(_ch: Any) -> None:
        return None

    def enrolled() -> Any:
        pytest.fail("the fleet read enrolled the process, which the announce enrolls once")

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(_ch, "connect_verified", connected)
    monkeypatch.setattr(_ch, "disconnect", connected)
    monkeypatch.setattr(ch_core, "get_client", object)
    monkeypatch.setattr(provider_command, "model_command", enrolled)
    ran: list[instance_absorb.Request] = []

    def absorb(request: instance_absorb.Request, stop: Any = None) -> instance_absorb.Outcome:
        ran.append(request)
        return instance_absorb.Outcome(["globex"])

    monkeypatch.setattr(instance_absorb, "absorb", absorb)
    # The lease a pass that copies holds (`test_instance_absorb_op`).
    monkeypatch.setattr(instance_absorb, "_run_alone", lambda work, *, why: work(lambda: False))
    args = argparse.Namespace(
        from_clickhouse="https://h",
        from_postgres=None,
        orgs=["globex"],
        as_org=None,
        wait_for_erasures=0,
        person_addresses_file=None,
        source_secret_file=None,
        live=live,
        dry_run=dry_run,
        abandon=None,
    )
    if lands:
        assert instance_absorb.run_absorb(args) == 0
        assert len(ran) == 1
    else:
        with pytest.raises(
            instance_absorb.AbsorbRefused,
            match=f"a live replica of this deployment runs a build before migration "
            f"{ABSORB_MIGRATION}",
        ):
            instance_absorb.run_absorb(args)
        assert ran == []
    assert asked == ([ABSORB_MIGRATION] if fleet is not None else [])


@pytest.mark.parametrize(
    ("authority", "here_pg", "refused"),
    [
        ("clickhouse", False, ""),
        ("postgres", True, ""),
        ("clickhouse", True, "Move the source to ClickHouse and Postgres first"),
        ("postgres", False, "move this deployment to ClickHouse and Postgres first"),
        # A switch begun and not finished: its Postgres holds the precopied heads alone.
        ("migrating", True, "finish it there with `loom authority switch --apply`"),
        ("migrating", False, "finish it there with `loom authority switch --apply`"),
        ("something-else", True, "the memory authority 'something-else'"),
    ],
)
def test_an_absorb_joins_two_deployments_of_one_authority(
    authority: str, here_pg: bool, refused: str
) -> None:
    class Src:
        def query(self, sql: str, parameters: object = None) -> object:
            return argparse.Namespace(result_rows=[(authority, "d1")])

    assert instance_absorb._source_deployment(Src(), "loom") == (authority, "d1")
    if not refused:
        instance_absorb._source_checks(authority, here_pg)
        return
    with pytest.raises(instance_absorb.AbsorbRefused, match=refused):
        instance_absorb._source_checks(authority, here_pg)


class _Source:
    """A source ClickHouse: its deployment_moves rows, its org directory and its orgs,
    answering the reads the fence makes as ClickHouse does, a time naive UTC, and keeping
    what it inserts."""

    def __init__(
        self,
        orgs: list[str],
        directory: dict[str, str],
        moved: str | None = None,
        released_at: datetime | None = None,
        target: str | None = None,
        recorded_at: datetime | None = None,
    ) -> None:
        from server.auth.local_orgs import COLUMNS

        self.orgs = orgs
        self.moved = moved  # the state of the absorb's source row, if it has one
        # The deployment the source row names, when an absorb into another wrote it.
        self.target = target
        self.recorded_at = recorded_at or _RECORDED  # when the source row was written
        self.released_at = released_at  # when a source row of it was released, if one was
        self.rows = {
            o: {c: None for c in COLUMNS}
            | {"org": o, "state": state, "version": 3, "origin": "admin", "display_name": o}
            for o, state in directory.items()
        }
        self.inserts: dict[str, list[dict[str, object]]] = {}

    def query(
        self, sql: str, parameters: dict[str, object] | None = None, settings: object = None
    ) -> object:
        from server.auth.local_orgs import COLUMNS

        if "deployment_moves" in sql and "'released'" in sql:
            since = as_aware_utc((parameters or {})["since"])
            found = [(int(self.released_at is not None and self.released_at >= since),)]
        elif "deployment_moves" in sql:
            row = {**_LANDED, "state": self.moved, "updated_at": self.recorded_at}
            if self.target is not None:
                row |= {"target": self.target, "started_at": _RECORDED - timedelta(days=2)}
            found = [tuple(_naive(row)[c] for c in MOVE_COLUMNS)] if self.moved else []
        elif "org_directory" in sql:
            found = [tuple(r[c] for c in COLUMNS) for r in self.rows.values()]
        elif "erasure_requests FINAL" in sql:
            found = []
        else:
            found = [(o,) for o in self.orgs]
        return argparse.Namespace(result_rows=found)

    def insert(
        self, table: str, rows: list[list[object]], column_names: list[str], **_: object
    ) -> None:
        name = table.rsplit(".", 1)[-1]
        self.inserts.setdefault(name, []).extend(
            dict(zip(column_names, r, strict=True)) for r in rows
        )


class _Stopping(_Source):
    """A source whose insert number `stop_at` fails once, as a run stopped between two
    writes does, and whose reads then answer what was written."""

    def __init__(self, orgs: list[str], directory: dict[str, str], stop_at: int) -> None:
        super().__init__(orgs, directory)
        self.stop_at = stop_at
        self.written = 0

    def insert(
        self, table: str, rows: list[list[object]], column_names: list[str], **_: object
    ) -> None:
        from server.auth.local_orgs import COLUMNS

        self.written += 1
        if self.written == self.stop_at:
            raise RuntimeError("the run stopped")
        super().insert(table, rows, column_names)
        for r in rows:
            row = dict(zip(column_names, r, strict=True))
            if table.endswith("deployment_moves"):
                self.moved = str(row["state"])
            else:
                self.rows[str(row["org"])] = {c: row.get(c) for c in COLUMNS}


def _naive(row: dict[str, Any]) -> dict[str, Any]:
    """`row` as ClickHouse answers it: each time naive UTC."""
    return {k: v.replace(tzinfo=None) if isinstance(v, datetime) else v for k, v in row.items()}


# When the absorb's source row was written.
_RECORDED = datetime(2030, 1, 1, tzinfo=UTC)
_LANDED = {
    "move_id": "absorb:d1:initech",
    "role": "target",
    "state": "moved",
    "source": "s",
    "target": "t",
    "from_shape": "clickhouse",
    "to_shape": "clickhouse",
    "started_at": _RECORDED - timedelta(days=1),
    "updated_at": _RECORDED + timedelta(hours=1),  # it landed after the source's row
    "actor": instance_absorb.ACTOR,
}


class _Here:
    """This deployment's ClickHouse, holding namespaces of `orgs`."""

    def __init__(self, orgs: list[str], landed: tuple[str, ...] = ()) -> None:
        self.orgs = orgs
        self.landed = landed

    def query(
        self, sql: str, parameters: dict[str, object] | None = None, settings: object = None
    ) -> object:
        if "move_partitions" in sql:
            return argparse.Namespace(
                result_rows=[(f"absorb:d1:{o}", json.dumps([o])) for o in self.landed]
            )
        if "deployment_moves" in sql:
            rows = [{**_LANDED, "move_id": f"absorb:d1:{o}"} for o in self.landed]
            return argparse.Namespace(result_rows=[tuple(r[k] for k in MOVE_COLUMNS) for r in rows])
        asked = (parameters or {}).get("orgs") or []
        held = [(o, 1) for o in self.orgs if o in asked] if "namespaces" in sql else []
        return argparse.Namespace(result_rows=held)


def _fence(
    src: _Source,
    orgs: list[str],
    here: tuple[str, ...] = (),
    landed: tuple[str, ...] = (),
    postgres: bool = False,
    said: list[str] | None = None,
) -> None:
    """The fence a first run writes, from the record it landed here, whose times are
    aware."""
    fence = instance_absorb._Fence(
        (src, "loom"),
        (_Here(list(here), landed), "loom"),
        src.orgs,
        directory=not postgres,
        say=said.append if said is not None else print,
    )
    fence.write(_LANDED, orgs)


def test_a_source_with_no_active_org_left_is_fenced_whole() -> None:
    # hooli was given here by an earlier absorb: suspended there, held here.
    src = _Source(["initech", "hooli"], {"hooli": "suspended"})
    _fence(src, ["initech"], here=("hooli",), landed=("hooli",))
    (moved,) = src.inserts["deployment_moves"]
    assert (moved["role"], moved["state"], moved["move_id"]) == (
        "source",
        "moved",
        _LANDED["move_id"],
    )
    # The orgs it gave are suspended, so with auth on a release serves none of them; hooli,
    # suspended already, is left as it is.
    (suspended,) = src.inserts["org_directory"]
    assert (suspended["org"], suspended["state"]) == ("initech", "suspended")


def test_last_org_fences_the_source_after_an_earlier_rename(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        instance_absorb,
        "_landed_rows",
        lambda dst, db, prefix: [{"move_id": prefix + "*=hooli=west"}],
    )
    src = _Source(["initech", "hooli"], {"hooli": "suspended"})
    _fence(src, ["initech"], here=("west",))
    assert src.inserts["deployment_moves"][0]["state"] == "moved"
    src = _Source(["initech", "hooli"], {"hooli": "suspended"})
    _fence(src, ["initech"], here=("hooli",))
    assert src.inserts["deployment_moves"][0]["state"] == "copied"
    # The source also has an unrelated, suspended west. Landing hooli under
    # its name leaves that west on the source.
    src = _Source(["hooli", "west"], {"west": "suspended"})
    _fence(src, ["hooli"], here=("west",))
    assert src.inserts["deployment_moves"][0]["state"] == "copied"


def test_a_whole_fence_stopped_between_its_writes_is_finished_by_the_rerun() -> None:
    """A run stopped after the fence's first write: the rerun leaves the source refusing
    to start and the org it gave suspended, so with auth on a release serves none of it.
    Fails when the record comes first, as a rerun returns once the source reads `moved`."""
    src = _Stopping(["initech"], {}, stop_at=2)
    with pytest.raises(RuntimeError, match="the run stopped"):
        _fence(src, ["initech"])
    _fence(src, ["initech"])
    assert (src.moved, src.rows["initech"]["state"]) == ("moved", "suspended")


def test_a_source_that_keeps_an_org_suspends_only_the_orgs_it_gave_away() -> None:
    src = _Source(["initech", "acme", "hooli"], {"acme": "active", "hooli": "active"})
    said: list[str] = []
    _fence(src, ["initech", "acme"], said=said)
    (record,) = src.inserts["deployment_moves"]
    assert (record["role"], record["state"]) == ("source", "copied")
    # The source serves hooli and refuses the orgs it gave only with auth on.
    (absorbed,) = [line for line in said if line.startswith("✓ absorbed.")]
    assert absorbed.startswith("✓ absorbed. The source still holds hooli. With auth on it serves")
    assert "With auth off nothing there holds initech, acme back: keep its servers" in absorbed
    written = {r["org"]: r for r in src.inserts["org_directory"]}
    assert set(written) == {"initech", "acme"}
    # The next version of a row the directory holds, a first row for an org it does not.
    assert (written["acme"]["version"], written["acme"]["origin"]) == (4, "admin")
    assert (written["initech"]["version"], written["initech"]["origin"]) == (1, "backfill")
    # A first row writes '' to the columns that take no Null.
    for column in ("owner_email", "delete_requested_by", "delete_reason", "delete_receipt_sha256"):
        assert written["initech"][column] == ""
    for row in written.values():
        assert row["state"] == "suspended" and row["suspended_at"] is not None


@pytest.mark.parametrize("state", ["moved", "released"])
def test_a_source_fenced_or_released_once_is_not_fenced_again(state: str) -> None:
    src = _Source(["initech"], {}, moved=state)
    row = instance_absorb._move_row(src, "loom", _LANDED["move_id"], "source")
    assert row == _naive({**_LANDED, "state": state, "updated_at": _RECORDED})
    _fence(src, ["initech"])
    assert src.inserts == {}


@pytest.mark.parametrize("state", ["released", "copied"])
def test_a_source_another_deployment_absorbed_under_the_key_is_fenced_by_this_absorb(
    state: str,
) -> None:
    """An absorb into another deployment, under the key every deployment gives an absorb
    of this source, recorded the source's row before this absorb landed: released since,
    or `copied` with orgs that deployment took deleted there since. This absorb took every
    org the source holds, so it fences the source whole, under its own target and start.
    The row is read naive, as ClickHouse answers it, and the first run's record is aware.
    Fails when the other deployment's row stops this fence, as the source then serves
    these orgs too, or when the two times are compared as they come."""
    src = _Source(["initech"], {}, moved=state, target="b")
    _fence(src, ["initech"])
    (moved,) = src.inserts["deployment_moves"]
    assert (moved["role"], moved["state"], moved["target"], moved["started_at"]) == (
        "source",
        "moved",
        _LANDED["target"],
        _LANDED["started_at"],
    )


@pytest.mark.parametrize("hours", [-1, 24], ids=["before-landing", "after-landing"])
def test_another_deployments_fence_under_the_key_is_refused_whenever_it_was_written(
    hours: int,
) -> None:
    """Another deployment's absorb fenced the source whole, after this absorb's last checks
    and before it landed, or after it landed and before its fence, on a rerun: both
    deployments serve the orgs. The fence refuses, naming that deployment and how to keep
    the orgs on one, and writes nothing. Fails when it fences over that row, which would
    print that the source is fenced for this deployment alone, or leaves it with a line
    that says nothing of the orgs served twice."""
    at = _LANDED["updated_at"] + timedelta(hours=hours)
    src = _Source(["initech"], {}, moved="moved", target="b", recorded_at=at)
    with pytest.raises(
        instance_absorb.AbsorbRefused,
        match=r"^an absorb into b fenced the source at \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z, "
        r"and this one landed here at 2030-01-01T01:00:00\.000Z: both deployments serve "
        "initech, so keep them on one deployment, and delete them on the other with "
        "org.delete$",
    ):
        _fence(src, ["initech"])
    assert src.inserts == {}


@pytest.mark.parametrize("state", ["released", "copied"])
def test_a_rerun_leaves_the_fence_another_deployment_wrote_after_this_absorb_landed(
    state: str,
) -> None:
    """This absorb landed, the source was released, and another deployment absorbed it and
    wrote its row under the same key. A rerun of this absorb leaves that row and the
    source's directory as they are. Fails when the rerun fences over the other
    deployment's row: a source released since would refuse to start, naming this
    deployment, which holds a copy from before that release."""
    later = _LANDED["updated_at"] + timedelta(days=1)
    src = _Source(["initech"], {}, moved=state, target="b", recorded_at=later)
    said: list[str] = []
    _fence(src, ["initech"], said=said)
    assert src.inserts == {}
    assert said == [
        f"  the source's row of this absorb names b, recorded {state} at "
        f"{iso_utc_ms(later)}, after this absorb landed: it is left as it is"
    ]


@pytest.mark.parametrize(
    ("fenced", "done"),
    [
        (None, ["copying", "revocations", "moved", "fence"]),
        ("while it copies", ["copying"]),
        ("after its commit", ["copying", "revocations"]),
        ("erasure during copy", ["copying"]),
        ("erasure during live copy", ["copying"]),
        ("erasure after commit", ["copying", "revocations"]),
    ],
)
def test_a_last_pass_is_refused_when_another_deployment_takes_the_source_meanwhile(
    monkeypatch: pytest.MonkeyPatch, fenced: str | None, done: list[str]
) -> None:
    """Last passes of two deployments over one stopped source both copy. When the other
    deployment's absorb fences the source while this pass copies, the pass is refused
    before its commit step (the revocations here, the Postgres copy under that
    authority), from which the orgs are served here; when it fences after that step, the
    pass is refused before the record that lands the orgs. Either refusal names how to
    let the absorb go. Fails when the pass checks the source only before it copies: it
    then lands orgs another deployment serves."""
    source = argparse.Namespace(describe="the ClickHouse at team-a", database="loom")
    here = argparse.Namespace(describe="the ClickHouse here", database="loom")
    checked = instance_absorb._Checked(
        (FakeClient(), source),
        (FakeClient(), here),
        None,
        "d1",
        ["acme"],
        instance_absorb._Telemetry(None, None),
    )
    events: list[str] = []
    taken = {"now": False}

    class Fence:
        def write(self, landed: dict[str, Any], orgs: list[str]) -> None:
            events.append("fence")

    def erasures(src, database, orgs, seconds, stop):
        assert orgs == ["acme"] and not seconds
        if fenced in {"erasure during copy", "erasure during live copy"} or (
            fenced == "erasure after commit" and "revocations" in events
        ):
            return frozenset({("acme", "completed-between-checks")})
        return frozenset()

    monkeypatch.setattr(instance_absorb, "_wait_for_erasures", erasures)

    def refuse_moved_away(*_: Any) -> None:
        if taken["now"]:
            raise instance_absorb._Taken(
                "an absorb into b took every org of the source", "x", at=datetime(2030, 1, 1)
            )

    def absorb_all(a: Any) -> Any:
        taken["now"] = fenced == "while it copies"
        if a.final:
            a.commit()
        taken["now"] = taken["now"] or fenced == "after its commit"
        return argparse.Namespace(rows=1, tables=[])

    monkeypatch.setattr(instance_absorb, "_refuse_moved_away", refuse_moved_away)
    monkeypatch.setattr(instance_absorb, "_refuse_absorbed_elsewhere", lambda *_: None)
    monkeypatch.setattr(instance_absorb, "_landed", lambda dst, db, key: False)
    monkeypatch.setattr(instance_absorb, "_begun_here", lambda checked, key: True)
    monkeypatch.setattr(instance_absorb, "_landed_rows", lambda dst, db, prefix: [])
    monkeypatch.setattr(
        instance_absorb, "_record_move", lambda client, db, row, say: events.append(row["state"])
    )
    monkeypatch.setattr(instance_absorb._Landing, "_settle", lambda self, say, stop: None)
    monkeypatch.setattr(instance_absorb._Landing, "_track_orgs", lambda *_: None)
    monkeypatch.setattr(
        instance_absorb._Landing,
        "_revocations",
        lambda self, say, held: events.append("revocations"),
    )
    monkeypatch.setattr(absorb_objects, "here", lambda: None)
    monkeypatch.setattr(cc, "absorb_telemetry", lambda a, pair: None)
    monkeypatch.setattr(cc, "absorb_all", absorb_all)
    landing = instance_absorb._Landing(checked, ["acme"], "absorb:d1:acme", None, Fence())  # type: ignore[arg-type]
    request = instance_absorb.Request(
        clickhouse="http://source:8123", dry_run=False, live=fenced == "erasure during live copy"
    )
    if fenced is None:
        assert landing.run(request, {}, {}, lambda line: None, lambda: False).landed
    elif fenced.startswith("erasure"):
        with pytest.raises(instance_absorb.AbsorbRefused, match="an erasure was requested"):
            landing.run(request, {}, {}, lambda line: None, lambda: False)
    else:
        with pytest.raises(
            instance_absorb.AbsorbRefused,
            match=r"took every org of the source. x; the claim of the absorb absorb:d1:acme "
            "begun here is let go by",
        ):
            landing.run(request, {}, {}, lambda line: None, lambda: False)
    assert events == done


@pytest.mark.parametrize(
    ("committed", "done"),
    [(False, ["copying", "postgres"]), (True, ["copying"])],
    ids=["this-run-committed", "an-earlier-run-committed"],
)
def test_a_last_pass_taken_meanwhile_after_its_postgres_copy_says_both_deployments_serve(
    monkeypatch: pytest.MonkeyPatch, committed: bool, done: list[str]
) -> None:
    """Under the Postgres authority the orgs are served here from the commit of a last
    pass's Postgres copy, and no abandon lets them go after that. When another
    deployment's absorb takes the source after the commit, in this run or an earlier one,
    the pass is refused and says both deployments serve the orgs, in place of the
    refusal's own advice, and names no abandon. Fails when it names the abandon, which
    refuses then, and every rerun is refused again, or keeps advice that cannot work."""
    source = argparse.Namespace(describe="the ClickHouse at team-a", database="loom")
    here = argparse.Namespace(describe="the ClickHouse here", database="loom")
    events: list[str] = []
    state = {"committed": committed, "taken": committed}

    class Side:
        def copy(self, a: Any, reseal: Any) -> None:
            events.append("postgres")
            state["committed"] = True

        def copied_orgs(self, key: str) -> list[str] | None:
            return ["acme"] if state["committed"] else None

    def refuse_moved_away(*_: Any) -> None:
        if state["taken"]:
            raise instance_absorb._Taken(
                "an absorb into b took every org of the source",
                "Absorb from that deployment's stores",
                at=datetime(2030, 1, 1),
            )

    def absorb_all(a: Any) -> Any:
        a.commit()
        state["taken"] = True
        return argparse.Namespace(rows=1, tables=[])

    checked = instance_absorb._Checked(
        (FakeClient(), source),
        (FakeClient(), here),
        Side(),
        "d1",
        ["acme"],
        instance_absorb._Telemetry(None, None),
    )  # type: ignore[arg-type]
    monkeypatch.setattr(instance_absorb, "_refuse_moved_away", refuse_moved_away)
    monkeypatch.setattr(instance_absorb, "_refuse_absorbed_elsewhere", lambda *_: None)
    monkeypatch.setattr(instance_absorb, "_landed", lambda dst, db, key: False)
    monkeypatch.setattr(instance_absorb, "_begun_here", lambda checked, key: True)
    monkeypatch.setattr(instance_absorb, "_landed_rows", lambda dst, db, prefix: [])
    monkeypatch.setattr(
        instance_absorb, "_record_move", lambda client, db, row, say: events.append(row["state"])
    )
    monkeypatch.setattr(instance_absorb._Landing, "_settle", lambda self, say, stop: None)
    monkeypatch.setattr(instance_absorb._Landing, "_track_orgs", lambda *_: None)
    monkeypatch.setattr(absorb_objects, "here", lambda: None)
    monkeypatch.setattr(cc, "absorb_telemetry", lambda a, pair: None)
    monkeypatch.setattr(cc, "absorb_all", absorb_all)
    landing = instance_absorb._Landing(checked, ["acme"], "absorb:d1:acme", None, None)  # type: ignore[arg-type]
    request = instance_absorb.Request(clickhouse="http://source:8123", dry_run=False)
    with pytest.raises(
        instance_absorb.AbsorbRefused,
        match=r"^an absorb into b took every org of the source. An absorb brought acme here "
        "as well: keep each org on one deployment, and delete it on the other with "
        "org.delete$",
    ):
        landing.run(request, {}, {}, lambda line: None, lambda: False, committed=committed)
    assert events == done


@pytest.mark.parametrize(("landed", "committed"), [(False, False), (True, False), (False, True)])
def test_an_absorb_whose_orgs_are_served_here_names_no_abandon(
    monkeypatch: pytest.MonkeyPatch, landed: bool, committed: bool
) -> None:
    """An abandon refuses once the absorb landed, and once a last pass committed its
    Postgres copy, from when its orgs are served here: a refusal names no abandon then.
    Fails when the hint offers an abandon that refuses."""
    here = argparse.Namespace(database="loom")

    class Side:
        def copied_orgs(self, key: str) -> list[str] | None:
            return ["acme"] if committed else None

    checked = instance_absorb._Checked(
        (FakeClient(), None),
        (FakeClient(), here),
        Side(),
        "d1",
        ["acme"],
        instance_absorb._Telemetry(None, None),
    )  # type: ignore[arg-type]
    monkeypatch.setattr(cc, "begun_absorbs", lambda dst, db, key: {key: ["acme"]})
    monkeypatch.setattr(cc, "recorded", lambda dst, db, key: {})
    monkeypatch.setattr(instance_absorb, "_landed", lambda dst, db, key: landed)
    hint = instance_absorb._abandon_hint(checked, "absorb:d1:acme")
    assert ("--abandon 'absorb:d1:acme'" in hint) == (not landed and not committed)


def test_a_source_that_kept_orgs_is_fenced_whole_by_a_rerun_once_they_left() -> None:
    """The last pass recorded the source `copied`, as hooli still served there; hooli was
    deleted there since. A rerun of the same absorb records it moved, so it refuses to
    start, and suspends nothing again."""
    src = _Source(["initech"], {"initech": "suspended"}, moved="copied")
    _fence(src, ["initech"], here=("initech",), landed=("initech",))
    (moved,) = src.inserts["deployment_moves"]
    assert (moved["role"], moved["state"], moved["move_id"]) == (
        "source",
        "moved",
        _LANDED["move_id"],
    )
    assert "org_directory" not in src.inserts


def test_a_source_that_still_serves_the_orgs_it_kept_is_left_copied_on_a_rerun(
    capsys: pytest.CaptureFixture[str],
) -> None:
    src = _Source(["initech", "hooli"], {"initech": "suspended"}, moved="copied")
    _fence(src, ["initech"], here=("initech",), landed=("initech",))
    assert src.inserts == {}
    assert "the source still serves hooli: run this again" in capsys.readouterr().out


def test_an_absorbed_org_reactivated_there_keeps_the_source_serving_on_a_rerun() -> None:
    """initech was reactivated on the source with org.update, and the orgs it kept are
    gone: a rerun judges initech too, which serves there again."""
    src = _Source(["initech"], {"initech": "active"}, moved="copied")
    _fence(src, ["initech"], here=("initech",), landed=("initech",))
    assert src.inserts == {}


def test_a_source_released_since_it_was_recorded_copied_is_not_fenced_by_a_rerun() -> None:
    """Another absorb fenced the source whole and the operator released it: a rerun of
    this absorb, with no org left there, keeps it serving."""
    released_at = _RECORDED + timedelta(minutes=5)
    src = _Source(["initech"], {"initech": "suspended"}, moved="copied", released_at=released_at)
    _fence(src, ["initech"], here=("initech",), landed=("initech",))
    assert src.inserts == {}


def test_a_release_before_the_source_was_recorded_copied_leaves_a_rerun_to_fence_it() -> None:
    """The source was released once before this absorb, by an earlier move: that release
    gave nothing back after this absorb, so a rerun with no org left fences it whole."""
    released_at = _RECORDED - timedelta(days=1)
    src = _Source(["initech"], {"initech": "suspended"}, moved="copied", released_at=released_at)
    _fence(src, ["initech"], here=("initech",), landed=("initech",))
    (moved,) = src.inserts["deployment_moves"]
    assert (moved["role"], moved["state"]) == ("source", "moved")


def test_an_org_in_the_source_s_directory_with_no_namespace_keeps_it_serving() -> None:
    """newco was created there with org.create and holds no namespace yet: it is an org
    the source serves, so the source is recorded `copied`, not fenced whole."""
    src = _Source(["initech"], {"newco": "active"})
    _fence(src, ["initech"])
    (row,) = src.inserts["deployment_moves"]
    assert row["state"] == "copied"


@pytest.mark.parametrize("namespaces", [False, True])
def test_an_org_with_only_the_row_a_start_gave_it_there_keeps_the_source_serving_if_used(
    namespaces: bool,
) -> None:
    """dev holds the row the source's start gives each configured org
    (`consolidate_ch.is_start_row`): with no namespace that shows no use of it, so the
    absorb of every org the source holds fences it whole; with one, dev keeps it serving."""
    src = _Source(["initech", "dev"] if namespaces else ["initech"], {"dev": "active"})
    src.rows["dev"] |= {"origin": "config", "version": 1}
    _fence(src, ["initech"])
    (row,) = src.inserts["deployment_moves"]
    assert row["state"] == ("copied" if namespaces else "moved")


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_release_counts_from_when_the_source_was_recorded_copied_on_the_table() -> None:
    """`_released_since` on the table's own definition: a source row released before the
    absorb's `copied` record leaves a rerun to fence the source, and one released since
    keeps it serving, unless a later version of its key fenced it again."""

    def released(*rows: str) -> bool:
        insert = (
            "INSERT INTO loom.deployment_moves (move_id, role, state, updated_at) VALUES "
            + ", ".join(rows)
        )
        # The count as the driver reads it, a number, whatever the release's JSON default.
        quote = "SET output_format_json_quote_64bit_integers = 0"
        client = migration_client(LocalCH(quote, ddl("deployment_moves"), insert))
        return instance_absorb._released_since(client, "loom", _RECORDED)

    assert not released("('m1', 'source', 'released', '2029-12-31 00:00:00')")
    assert released("('m1', 'source', 'released', '2030-01-01 00:05:00')")
    # Fenced again after the release: the later version is the row.
    assert not released(
        "('m1', 'source', 'released', '2030-01-01 00:05:00')",
        "('m1', 'source', 'moved', '2030-01-01 00:06:00')",
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_boot_s_refusal_reads_what_it_names_from_the_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`moved_away.moved_refusal` on the table's own definition: a move's fence and an
    absorb's, under each authority, each give their refusal. Fails when the read stops
    selecting a column the refusal reads, which every fenced boot would then raise on."""
    monkeypatch.setattr(org_registry, "gates_locally", lambda: True)

    def refusal(move_id: str, shape: str) -> str:
        insert = (
            "INSERT INTO loom.deployment_moves "
            "(move_id, role, target, from_shape, state, updated_at) VALUES "
            f"('{move_id}', 'source', 'ClickHouse https://new/loom', '{shape}', 'moved', "
            "'2030-01-01 00:00:00')"
        )
        return str(asyncio.run(moved_away.moved_refusal(LocalCH(ddl("deployment_moves"), insert))))

    moved = refusal("m1", "clickhouse")
    assert moved.startswith("this deployment moved to ClickHouse https://new/loom at 2030-01-01")
    absorbed = refusal("absorb:d1:*", "clickhouse")
    assert "those orgs suspended in this deployment's directory" in absorbed
    assert "Nothing here holds those orgs back" in refusal("absorb:d1:*", moved_away.POSTGRES_SHAPE)


def test_under_the_postgres_authority_the_source_s_clickhouse_directory_keeps_nothing_serving() -> (
    None
):
    """Under the Postgres authority nothing reads the source's ClickHouse org directory,
    which a move copied: an org active only there serves nothing, so the absorb of every
    org the source holds fences it whole and suspends nothing."""
    src = _Source(["initech"], {"newco": "active"})
    _fence(src, ["initech"], postgres=True)
    (moved,) = src.inserts["deployment_moves"]
    assert (moved["role"], moved["state"]) == ("source", "moved")
    assert "org_directory" not in src.inserts


def test_the_bot_filter_binds_any_number_of_names_held_here() -> None:
    """A central deployment's bot names can pass one form field
    (`http_max_field_value_size`): the filter binds them in as many parameters as they
    need, each name once."""
    from server.core import ch_params

    held = [f"bot-{n:05d}-of-another-org" for n in range(20_000)]
    sql, params = cc.bot_filter("loom", ["acme"], held)
    assert len(params) > 1
    assert sorted(n for names in params.values() for n in names) == held
    for name in params:
        assert sum(map(ch_params.rendered_width, params[name])) <= ch_params.FIELD_BYTES
        assert f"name NOT IN {{{name}:Array(String)}}" in sql


def test_an_org_suspended_for_another_reason_keeps_the_source_serving_its_rows() -> None:
    # hooli is suspended on the source and was never absorbed here: fencing the source whole
    # would leave its rows where nothing serves them.
    src = _Source(["initech", "hooli"], {"hooli": "suspended"})
    _fence(src, ["initech"])
    (record,) = src.inserts["deployment_moves"]
    assert (record["role"], record["state"]) == ("source", "copied")
    assert {r["org"] for r in src.inserts["org_directory"]} == {"initech"}


def test_every_org_the_source_holds_is_one_absorb_across_its_passes() -> None:
    key = instance_absorb.record_key
    # An org the source took on between passes leaves the record where it was, and a pass
    # that names every org the source holds, a live one did not, finds that record.
    assert key("d1", ["acme"], ["acme"]) == "absorb:d1:*"
    assert key("d1", ["acme", "globex"], ["globex", "acme"]) == "absorb:d1:*"
    assert key("d1", ["acme"], ["acme", "globex"]) == "absorb:d1:acme"


def test_a_named_absorb_resumes_its_record_once_the_source_holds_only_its_orgs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass of acme, whose source let globex go since an earlier pass of acme alone, brings
    every org the source holds: it resumes the record of acme, landed or not, rather than
    open one whose first pass would refuse the rows acme's passes copied. An absorb of the
    whole source begun here keeps its own record."""
    begun: dict[str, dict[tuple[str, str], cc.Done]] = {}
    states: dict[str, str] = {}
    monkeypatch.setattr(cc, "recorded", lambda client, database, key: begun.get(key, {}))
    monkeypatch.setattr(
        cc,
        "begun_absorbs",
        lambda client, db, prefix: {
            k: cc.recorded_orgs(v) for k, v in begun.items() if k.startswith(prefix)
        },
    )
    monkeypatch.setattr(
        instance_absorb,
        "_move_row",
        lambda client, db, key, role: {"state": states[key]} if key in states else None,
    )
    here = argparse.Namespace(database="loom")
    checked = instance_absorb._Checked(
        (FakeClient(), None),
        (FakeClient(), here),
        None,
        "d1",
        ["acme"],
        instance_absorb._Telemetry(None, None),
    )
    key = instance_absorb._absorb_key
    assert key(checked, ["acme"]) == "absorb:d1:*"
    begun["absorb:d1:acme"] = {("memory", "all"): cc.Done("p1", 3, 7)}
    assert key(checked, ["acme"]) == "absorb:d1:acme"
    begun.clear()
    states["absorb:d1:acme"] = "moved"
    assert key(checked, ["acme"]) == "absorb:d1:acme"
    begun["absorb:d1:*"] = {("memory", "all"): cc.Done("p1", 3, 7)}
    assert key(checked, ["acme"]) == "absorb:d1:*"
    # A pass of some of the orgs keys its own record.
    some = instance_absorb._Checked(
        (FakeClient(), None),
        (FakeClient(), here),
        None,
        "d1",
        ["acme", "globex"],
        instance_absorb._Telemetry(None, None),
    )
    assert key(some, ["acme"]) == "absorb:d1:acme"


def test_a_landed_absorb_of_the_whole_source_that_brought_none_of_the_orgs_keeps_no_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass of globex, whose released source took globex on and let acme go since an
    absorb of every org it held landed acme here, keys the record of globex under the
    ClickHouse authority. A landed absorb that brought one of the orgs, or one not landed,
    keeps the key, as under the Postgres authority, where an absorb takes the whole source
    once and the orgs it did not bring come by a merge."""
    whole = "absorb:d1:*"
    begun = {whole: {cc.ORGS_RECORD: cc.Done(json.dumps(["acme"]), 1, 0)}}
    states = {whole: "moved"}
    monkeypatch.setattr(cc, "recorded", lambda client, database, key: begun.get(key, {}))
    monkeypatch.setattr(
        cc,
        "begun_absorbs",
        lambda client, db, prefix: {
            k: cc.recorded_orgs(v) for k, v in begun.items() if k.startswith(prefix)
        },
    )
    monkeypatch.setattr(
        instance_absorb,
        "_move_row",
        lambda client, db, key, role: {"state": states[key]} if key in states else None,
    )
    here = argparse.Namespace(database="loom")

    def checked(held: list[str], side: Any = None) -> Any:
        return instance_absorb._Checked(
            (FakeClient(), None),
            (FakeClient(), here),
            side,
            "d1",
            held,
            instance_absorb._Telemetry(None, None),
        )

    key = instance_absorb._absorb_key
    assert key(checked(["globex"]), ["globex"]) == "absorb:d1:globex"
    assert key(checked(["acme", "globex"]), ["acme", "globex"]) == whole
    assert key(checked(["globex"], side=object()), ["globex"]) == whole
    states[whole] = "copying"
    assert key(checked(["globex"]), ["globex"]) == whole


def test_a_pass_of_some_orgs_refuses_once_an_absorb_of_all_was_begun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    begun: dict[str, dict[tuple[str, str], cc.Done]] = {}
    states: dict[str, str] = {}
    monkeypatch.setattr(cc, "recorded", lambda client, database, key: begun.get(key, {}))
    monkeypatch.setattr(
        instance_absorb,
        "_move_row",
        lambda client, db, key, role: {"state": states[key]} if key in states else None,
    )
    source = argparse.Namespace(describe="the ClickHouse at team-a")
    checked = instance_absorb._Checked(
        (FakeClient(), source),
        (FakeClient(), argparse.Namespace(database="loom")),
        None,
        "d1",
        ["acme", "globex"],
        instance_absorb._Telemetry(None, None),
    )
    instance_absorb._refuse_beside_whole(checked)
    begun["absorb:d1:*"] = {("memory", "all"): cc.Done("p1", 3, 7)}
    states["absorb:d1:*"] = "copying"
    with pytest.raises(
        instance_absorb.AbsorbRefused,
        match="an absorb of every org the ClickHouse at team-a holds was begun here: run it "
        "again with no --org",
    ):
        instance_absorb._refuse_beside_whole(checked)
    # Once it landed, an org the source took on since comes by its own absorb.
    states["absorb:d1:*"] = "moved"
    instance_absorb._refuse_beside_whole(checked)


@pytest.mark.parametrize(
    ("postgres", "how"),
    [
        (False, "bring them with --org initech --org umbrella"),
        # An absorb under the Postgres authority brings every org the source holds.
        (True, "merge them with `loom instance merge`"),
    ],
)
def test_a_landed_absorb_of_every_org_names_the_orgs_the_source_took_on_since(
    postgres: bool, how: str
) -> None:
    refuse = instance_absorb._refuse_taken_on
    refuse(["acme", "globex"], ["acme", "globex"], postgres=postgres)
    refuse(["acme", "globex"], ["acme"], postgres=postgres)
    with pytest.raises(
        instance_absorb.AbsorbRefused,
        match=re.escape(f"landed acme, globex here; it holds initech, umbrella since: {how}"),
    ):
        refuse(["acme", "globex"], ["acme", "initech", "umbrella"], postgres=postgres)


def _resumed(
    monkeypatch: pytest.MonkeyPatch,
    held: list[str],
    begun: dict[str, list[str]],
    landed: str | None = None,
    side: Any = None,
) -> tuple[list[tuple[list[str], bool]], list[list[str]]]:
    """`absorb` over a source that holds `held`, with the absorbs `begun` here (each key
    with the orgs it copied rows of), the one keyed `landed` landed. The deletes of
    `_Landing._track_orgs` and the fence's writes, each with its orgs."""
    source = argparse.Namespace(describe="the ClickHouse at team-a", database="loom")
    here = argparse.Namespace(database="loom")
    checked = instance_absorb._Checked(
        (FakeClient(), source),
        (FakeClient(), here),
        side,
        "d1",
        held,
        instance_absorb._Telemetry(None, None),
    )
    records = {k: {cc.ORGS_RECORD: cc.Done(json.dumps(v), len(v), 0)} for k, v in begun.items()}
    monkeypatch.setattr(instance_absorb, "_checked", lambda request, say: checked)
    monkeypatch.setattr(cc, "abandon_begun", lambda client, db, key: False)
    monkeypatch.setattr(instance_absorb, "_refuse_moved_away", lambda src, db, dst, here: None)
    monkeypatch.setattr(instance_absorb, "_refuse_absorbed_elsewhere", lambda checked, orgs: None)
    monkeypatch.setattr(cc, "recorded", lambda client, db, key: records.get(key, {}))
    monkeypatch.setattr(
        cc,
        "begun_absorbs",
        lambda client, db, prefix: {k: v for k, v in begun.items() if k.startswith(prefix)},
    )
    monkeypatch.setattr(
        instance_absorb,
        "_move_row",
        lambda client, db, key, role: {**_LANDED, "move_id": key} if key == landed else None,
    )
    dropped: list[tuple[list[str], bool]] = []
    fenced: list[list[str]] = []

    def track(self: Any, done: Any, committed: bool, say: Any) -> None:
        dropped.append((self.orgs_left(done, committed), committed))

    monkeypatch.setattr(instance_absorb._Landing, "_track_orgs", track)
    monkeypatch.setattr(
        instance_absorb._Fence, "write", lambda self, landed, orgs: fenced.append(orgs)
    )
    return dropped, fenced


def test_a_pass_none_of_whose_orgs_the_source_holds_now_deletes_what_was_copied_of_them(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Earlier passes of acme copied its rows while it served; the source let acme go
    since. The next pass of acme copies nothing and deletes those copies, which nothing
    else would; a dry run says so and deletes nothing."""
    dropped, fenced = _resumed(monkeypatch, ["initech"], {"absorb:d1:acme": ["acme"]})
    request = instance_absorb.Request(clickhouse="http://source:8123", orgs=("acme",))
    assert instance_absorb.absorb(request) == instance_absorb.Outcome(["acme"])
    assert dropped == []
    assert "acme left the source since an earlier pass: the run deletes" in capsys.readouterr().out
    run = dataclasses.replace(request, dry_run=False)
    assert instance_absorb.absorb(run) == instance_absorb.Outcome(["acme"])
    assert (dropped, fenced) == ([(["acme"], False)], [])


def test_a_pass_none_of_whose_orgs_the_source_holds_refuses_once_its_postgres_was_copied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority, once the absorb's Postgres copy committed, the orgs have
    been served here: a pass deletes nothing of them, whatever the source holds now."""

    class Side:
        def copied(self, absorb_id: str) -> bool:
            return True

    dropped, _ = _resumed(monkeypatch, ["initech"], {"absorb:d1:acme": ["acme"]}, side=Side())
    request = instance_absorb.Request(clickhouse="http://source:8123", orgs=("acme",))
    with pytest.raises(
        instance_absorb.AbsorbRefused,
        match="copy brought acme, and the source holds none of them now",
    ):
        instance_absorb.absorb(dataclasses.replace(request, dry_run=False))
    assert dropped == []


def test_a_pass_with_nothing_of_its_orgs_left_here_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resumed(monkeypatch, ["initech"], {"absorb:d1:acme": []})
    request = instance_absorb.Request(clickhouse="http://source:8123", orgs=("acme",))
    with pytest.raises(instance_absorb.AbsorbRefused, match="team-a holds none of acme now"):
        instance_absorb.absorb(dataclasses.replace(request, dry_run=False))


@pytest.mark.parametrize("landed", [False, True])
def test_a_run_of_every_org_of_a_source_that_holds_none_resumes_the_absorb_of_all(
    monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    """The source let every org go since an absorb of all of them began here. A run of
    every org takes that absorb: once landed it fences the source (left `copied` while
    other orgs served there), else it deletes what was copied."""
    whole = "absorb:d1:*"
    dropped, fenced = _resumed(
        monkeypatch, [], {whole: ["acme", "globex"]}, landed=whole if landed else None
    )
    request = instance_absorb.Request(clickhouse="http://source:8123", dry_run=False)
    out = instance_absorb.absorb(request)
    if landed:
        assert (out, fenced, dropped) == (
            instance_absorb.Outcome(["acme", "globex"], landed=True),
            [["acme", "globex"]],
            [],
        )
    else:
        assert (out, fenced, dropped) == (
            instance_absorb.Outcome(["acme", "globex"]),
            [],
            [(["acme", "globex"], False)],
        )


def test_a_run_of_every_org_of_a_source_that_holds_none_and_no_absorb_of_all_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resumed(monkeypatch, [], {"absorb:d1:acme": ["acme"]})
    request = instance_absorb.Request(clickhouse="http://source:8123", dry_run=False)
    with pytest.raises(instance_absorb.AbsorbRefused, match="team-a holds no org"):
        instance_absorb.absorb(request)


class _Recorder:
    """This deployment's ClickHouse as an absorb's org claim and record, and its deletes,
    see it: each write, `claim` or `orgs`, with the orgs it names."""

    def __init__(self, done: dict[tuple[str, str], cc.Done]) -> None:
        self.done = done
        self.records: list[tuple[str, list[str]]] = []

    def insert(self, table: str, rows: list[list[Any]], **kw: Any) -> None:
        assert table == "loom.move_partitions" and rows[0][1] == ""
        self.records.append((rows[0][2], json.loads(rows[0][3])))


def test_a_claim_is_versioned_after_the_one_it_replaces() -> None:
    """A claim written to replace another is versioned a millisecond after it, whatever
    the clock reads: `move_partitions` keeps a row's latest version, and of two equal ones
    either may stay, the claim a refused check put back or the one it replaced."""
    rows: list[list[Any]] = []

    class Here:
        def insert(self, table: str, data: list[list[Any]], **kw: Any) -> None:
            rows.append(data[0])

    first = cc.claim_orgs(Here(), "loom", "absorb:d:*", ["acme", "sandbox"])
    assert first.microsecond % 1000 == 0 and rows[-1][6] == first
    assert cc.claim_orgs(Here(), "loom", "absorb:d:*", ["acme"], after=first) > first
    ahead = first + timedelta(seconds=5)
    back = cc.claim_orgs(Here(), "loom", "absorb:d:*", ["acme"], after=ahead)
    assert back == ahead + timedelta(milliseconds=1) and rows[-1][6] == back
    assert rows[-1][:4] == ["absorb:d:*", "", "claim", '["acme"]']
    assert datetime.now(UTC) < back


@pytest.mark.parametrize("committed", [False, True])
def test_an_org_that_left_the_source_between_passes_takes_what_was_copied_of_it(
    monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    from server.core import object_store

    done = {cc.ORGS_RECORD: cc.Done(json.dumps(["acme", "globex"]), 2, 0)}
    dst = _Recorder(done)
    deleted: list[Any] = []
    monkeypatch.setattr(
        cc,
        "drop_orgs",
        lambda client, db, orgs: deleted.append(("rows", db, orgs)) or {"memory": 4},
    )
    monkeypatch.setattr(
        cc,
        "copied_objects",
        lambda client, db, orgs, root: (deleted.append(("named", orgs, root)), ["s3://c/o"])[1],
    )

    async def delete_locations(locations: list[str]) -> None:
        deleted.append(("objects", locations))

    monkeypatch.setattr(object_store, "delete_locations", delete_locations)
    monkeypatch.setattr(
        absorb_objects, "here", lambda: absorb_objects.Relocation("s3://central/loom")
    )

    class Side:
        def drop_worker_state(self, orgs: list[str]) -> int:
            deleted.append(("state", orgs))
            return 1

    checked = instance_absorb._Checked(
        (FakeClient(), None),
        (dst, argparse.Namespace(database="loom")),
        Side(),  # type: ignore[arg-type]
        "d1",
        ["acme", "initech"],
        instance_absorb._Telemetry(None, "loom_telemetry"),
    )
    landing = instance_absorb._Landing(checked, ["acme", "initech"], "absorb:d1:*", None, None)  # type: ignore[arg-type]
    checks: list[tuple[list[str], str, bool]] = []

    def check(c: Any, orgs: list[str], own: str, *, resuming: bool) -> None:
        checks.append((orgs, own, resuming))

    monkeypatch.setattr(instance_absorb, "_check_claimed", check)
    lines: list[str] = []
    if committed:
        with pytest.raises(
            instance_absorb.AbsorbRefused,
            match="copy brought acme, globex, and the source holds acme, initech now",
        ):
            landing._track_orgs(done, True, lines.append)
        assert (dst.records, deleted) == ([], [])
        # The same orgs as the copy's pass a rerun through, claimed as they were.
        landing.orgs = ["acme", "globex"]
        landing._track_orgs(done, True, lines.append)
        assert (dst.records, deleted, lines) == ([("claim", ["acme", "globex"])], [], [])
        return
    landing._track_orgs(done, False, lines.append)
    # The new org is claimed before a row of it lands, checked again once claimed, and
    # recorded once checked; the one that left goes from the record after its rows, then
    # from the claim.
    assert dst.records == [
        ("claim", ["acme", "globex", "initech"]),
        ("orgs", ["acme", "globex", "initech"]),
        ("orgs", ["acme", "initech"]),
        ("claim", ["acme", "initech"]),
    ]
    assert checks == [(["initech"], "absorb:d1:*", True)]
    assert deleted == [
        ("named", ["globex"], "s3://central/loom"),
        ("objects", ["s3://c/o"]),
        ("rows", "loom", ["globex"]),
        ("rows", "loom_telemetry", ["globex"]),
        ("state", ["globex"]),
    ]
    assert lines == [
        "  globex left the source since an earlier pass; deleted what was copied of them "
        "here: 8 rows, 1 objects in this deployment's bucket, 1 vector state rows"
    ]
    # A later pass with the same orgs claims them as they were, and records nothing.
    dst.records.clear()
    landing._track_orgs(
        {cc.ORGS_RECORD: cc.Done(json.dumps(["acme", "initech"]), 2, 0)}, False, lines.append
    )
    assert dst.records == [("claim", ["acme", "initech"])]


def test_the_orgs_a_source_holds_are_read_once_its_version_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker names an absorb's orgs before its pass: a source of another version
    refuses first, as the pass would, since it may hold none of the tables they are read
    from."""
    from server.cli import move_ch

    def older(*args: object) -> None:
        raise instance_absorb.AbsorbRefused("the source is on an older Loom version")

    def unread(*args: object) -> list[str]:
        raise AssertionError("the orgs were read before the version was checked")

    monkeypatch.setattr(instance_absorb_pg(), "enabled", lambda: False)
    opened: list[FakeClient] = []
    monkeypatch.setattr(move_ch, "connect", opening(opened))
    monkeypatch.setattr(move_ch, "refuse_rebuilding", lambda client, database: None)
    monkeypatch.setattr(instance_absorb, "_source_deployment", lambda *a: ("clickhouse", "d1"))
    monkeypatch.setattr(instance_absorb, "_check_here_version", lambda *args: None)
    monkeypatch.setattr(instance_absorb, "_refuse_moved_away", lambda *args: None)
    monkeypatch.setattr(instance_absorb, "_check_source_version", older)
    monkeypatch.setattr(instance_absorb, "_held_there", unread)
    every = instance_absorb.Request(clickhouse="https://team-a:8443/loom")
    with pytest.raises(instance_absorb.AbsorbRefused, match="older Loom version"):
        instance_absorb.source_orgs(every)
    # A refused check closes both clients it opened.
    assert [c.closed for c in opened] == [True, True]
    named = instance_absorb.Request(clickhouse="https://team-a:8443/loom", orgs=("b", "a", "b"))
    assert instance_absorb.source_orgs(named) == ["a", "b"]


def test_the_source_client_is_closed_when_this_deployments_cannot_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import move_ch

    monkeypatch.setattr(instance_absorb_pg(), "enabled", lambda: False)
    opened: list[FakeClient] = []

    def connect(endpoint: object) -> FakeClient:
        if opened:
            raise OSError("this deployment's ClickHouse refused the connection")
        opened.append(FakeClient())
        return opened[-1]

    monkeypatch.setattr(move_ch, "connect", connect)
    every = instance_absorb.Request(clickhouse="https://team-a:8443/loom")
    with pytest.raises(OSError, match="refused the connection"):
        instance_absorb.source_orgs(every)
    assert [c.closed for c in opened] == [True]


def test_a_client_that_fails_to_close_leaves_the_checks_error_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import move_ch

    class Stuck(FakeClient):
        def close(self) -> None:
            raise OSError("the pool could not close")

    def older(*args: object) -> None:
        raise instance_absorb.AbsorbRefused("the source is on an older Loom version")

    monkeypatch.setattr(instance_absorb_pg(), "enabled", lambda: False)
    opened: list[FakeClient] = []

    def connect(endpoint: object) -> FakeClient:
        opened.append(FakeClient() if opened else Stuck())
        return opened[-1]

    monkeypatch.setattr(move_ch, "connect", connect)
    monkeypatch.setattr(move_ch, "refuse_rebuilding", lambda client, database: None)
    monkeypatch.setattr(instance_absorb, "_source_deployment", lambda *a: ("clickhouse", "d1"))
    monkeypatch.setattr(instance_absorb, "_check_here_version", lambda *args: None)
    monkeypatch.setattr(instance_absorb, "_refuse_moved_away", lambda *args: None)
    monkeypatch.setattr(instance_absorb, "_check_source_version", older)
    every = instance_absorb.Request(clickhouse="https://team-a:8443/loom")
    with pytest.raises(instance_absorb.AbsorbRefused, match="older Loom version"):
        instance_absorb.source_orgs(every)
    assert opened[1].closed


def test_a_unit_recorded_for_other_orgs_is_judged_by_its_tally() -> None:
    def org_set(orgs: list[str]) -> str:
        return cc.Absorb(None, None, orgs, "r", "a", None).org_set  # type: ignore[arg-type]

    assert org_set(["acme", "globex"]) == org_set(["globex", "acme"])
    assert org_set(["acme"]) != org_set(["acme", "globex"])


def test_a_pass_while_the_source_serves_refuses_once_its_postgres_was_copied() -> None:
    live = instance_absorb.Request(clickhouse="https://h", live=True)
    last = instance_absorb.Request(clickhouse="https://h")
    with pytest.raises(instance_absorb.AbsorbRefused, match="finish with the last pass"):
        instance_absorb._check_pass(live, True)
    instance_absorb._check_pass(last, True)
    instance_absorb._check_pass(live, False)


@pytest.mark.parametrize("org", ["*", "-", ""])
def test_an_org_named_on_the_command_line_must_name_a_tenant(org: str) -> None:
    request = instance_absorb.Request(clickhouse="https://h", orgs=(org,))
    source = argparse.Namespace(describe="s")
    with pytest.raises(instance_absorb.AbsorbRefused, match="--org"):
        instance_absorb._absorbed_orgs(request, ["acme"], source)


def test_an_org_named_that_the_source_does_not_hold_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first pass refuses an org the source does not hold, and names the abandon of the
    claim a first pass of the same orgs stopped while it checked left here."""
    claims: dict[str, list[str]] = {}
    monkeypatch.setattr(cc, "begun_absorbs", lambda client, db, prefix: dict(claims))
    monkeypatch.setattr(instance_absorb, "_landed", lambda client, db, key: False)
    source = move_ch.Endpoint("the ClickHouse at team-a", "loom", lambda: None, "server")
    here = move_ch.Endpoint("here", "loom", lambda: None, "server")
    checked = instance_absorb._Checked(
        (FakeClient(), source),
        (FakeClient(), here),
        None,
        "d",
        ["acme", "globex"],
        instance_absorb._Telemetry(None, None),
    )
    refused = r"--org acmee: the ClickHouse at team-a holds no such org \(it holds acme, globex\)"
    with pytest.raises(instance_absorb.AbsorbRefused, match=refused + "$"):
        instance_absorb._refuse_unheld(["acmee"], checked, "absorb:d:acmee")
    claims["absorb:d:acmee"] = ["acmee"]
    with pytest.raises(instance_absorb.AbsorbRefused) as left:
        instance_absorb._refuse_unheld(["acmee"], checked, "absorb:d:acmee")
    assert str(left.value).endswith(
        "; the claim of the absorb absorb:d:acmee begun here is let go by `loom instance "
        "absorb --abandon 'absorb:d:acmee' --apply`, which deletes what its passes copied"
    )
    instance_absorb._refuse_unheld(["acme"], checked, "absorb:d:acme")


def test_the_tables_whose_rows_name_a_bucket_object_are_the_ones_that_can() -> None:
    named = {
        m.group(1)
        for m in re.finditer(
            r"CREATE TABLE (?:IF NOT EXISTS )?loom\.`?(\w+)`?\s*\(([^;]*?)\)\s*ENGINE",
            SCHEMA.read_text(),
            re.S,
        )
        if re.search(r"^\s*`location`\s", m.group(2), re.M)
    }
    assert named == set(absorb_objects.CH_TABLES)


class _Located:
    """A source whose `document_blobs` names objects under one root, of which `sample`
    is one."""

    def __init__(self, n: int, root: str = "s3://team/loom/originals") -> None:
        self.n, self.root = n, root
        self.sql: list[str] = []

    def query(self, sql: str, parameters: object = None) -> object:
        self.sql.append(sql)
        rows = [(self.root, self.n, f"{self.root}/globex/team/{'a' * 64}/w1")]
        return argparse.Namespace(result_rows=rows if self.n and "document_blobs" in sql else [])


def _found(src: _Located) -> dict[str, tuple[int, dict[str, str]]]:
    return {"ClickHouse": instance_absorb._bucket_objects(src, "loom", ["globex"])}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("catalog", [True, False])
def test_the_object_probe_counts_every_row_and_reads_the_catalog_s_latest_version(
    catalog: bool,
) -> None:
    """A re-upload names a new object, and once a merge drops the replaced row the source's
    bucket walk deletes the object it named: the probe reads the latest version's object,
    which the copy takes, and counts the original once. Each upload record counts and
    offers no object to read, as one can name an object the walk deleted, under a root of
    its own too. Under the Postgres authority (`catalog` false) the ClickHouse rows only
    count: they stopped changing at the switch."""
    root, other, sha = "s3://team/loom/originals", "s3://old/loom/originals", "a" * 64
    replaced, latest = (f"{root}/globex/team/{sha}/{w}" for w in ("w1", "w2"))
    rows = ((1, replaced), (2, latest))
    inserts = [
        f"INSERT INTO loom.{table} (org, namespace, sha256, created_at, location) "
        f"VALUES ('globex', 'team', '{sha}', '2030-01-0{day} 00:00:00', '{location}')"
        for table, extra in (
            ("document_blobs", ()),
            ("blob_uploads", ((3, f"{other}/globex/team/{sha}/w3"),)),
        )
        for day, location in (*rows, *extra)
    ]
    stopped = "SYSTEM STOP MERGES loom.document_blobs"
    local = LocalCH(ddl("document_blobs"), ddl("blob_uploads"), stopped, *inserts)
    got = instance_absorb._bucket_objects(
        migration_client(local), "loom", ["globex"], catalog=catalog
    )
    assert got == ((4, {root: latest, other: ""}) if catalog else (5, {root: "", other: ""}))


def test_a_root_whose_rows_name_no_object_a_pass_copies_is_planned_and_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import object_store

    monkeypatch.setattr(
        absorb_objects, "here", lambda: absorb_objects.Relocation("s3://central/loom/originals")
    )
    monkeypatch.setattr(object_store, "readable", lambda loc: pytest.fail(loc.uri()))
    said: list[str] = []
    found = {"ClickHouse": (2, {"s3://old/loom/originals": ""})}
    instance_absorb._check_bucket_objects(found, said.append)
    assert said == [
        "  2 rows name objects under s3://old/loom/originals: each object the catalog or "
        "the offloads name is copied into this deployment's bucket (s3://central/loom/originals) "
        "before its row lands, and every row names its place there"
    ]


def test_originals_in_the_source_s_bucket_refuse_a_deployment_with_none_to_copy_them_into(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(absorb_objects, "here", lambda: None)
    with pytest.raises(instance_absorb.AbsorbRefused, match="2 rows of these orgs name objects"):
        instance_absorb._check_bucket_objects(_found(_Located(2)), print)
    # A source with no original in a bucket needs none here.
    instance_absorb._check_bucket_objects(_found(_Located(0)), print)


def test_originals_under_this_deployment_s_own_prefix_or_one_nested_with_it_refuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(absorb_objects, "here", lambda: absorb_objects.Relocation("s3://team/loom"))
    for root in ("s3://team/loom", "s3://team/loom/originals", "s3://team"):
        with pytest.raises(instance_absorb.AbsorbRefused, match="shares keys"):
            instance_absorb._check_bucket_objects(_found(_Located(1, root)), print)


def test_originals_this_deployment_reads_are_planned_into_its_bucket_and_others_refuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import object_store

    monkeypatch.setattr(
        absorb_objects, "here", lambda: absorb_objects.Relocation("s3://central/loom/originals")
    )
    probed: list[str] = []
    monkeypatch.setattr(object_store, "readable", lambda loc: probed.append(loc.uri()) or True)
    said: list[str] = []
    instance_absorb._check_bucket_objects(_found(_Located(3)), said.append)
    assert probed == [f"s3://team/loom/originals/globex/team/{'a' * 64}/w1"]
    assert said == [
        "  3 rows name objects under s3://team/loom/originals: each object the catalog or "
        "the offloads name is copied into this deployment's bucket (s3://central/loom/originals) "
        "before its row lands, and every row names its place there"
    ]
    monkeypatch.setattr(object_store, "readable", lambda loc: False)
    with pytest.raises(instance_absorb.AbsorbRefused, match="credentials do not read"):
        instance_absorb._check_bucket_objects(_found(_Located(3)), print)


def test_originals_both_stores_name_are_planned_once_and_each_root_is_probed_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the source's ClickHouse and Postgres rows name the same
    originals: one plan line, the larger count, a probe per root."""
    from server.core import object_store

    monkeypatch.setattr(
        absorb_objects, "here", lambda: absorb_objects.Relocation("s3://central/loom/originals")
    )
    probed: list[str] = []
    monkeypatch.setattr(object_store, "readable", lambda loc: probed.append(loc.uri()) or True)
    said: list[str] = []
    found = _found(_Located(3))
    found["Postgres"] = (4, {"s3://team/loom/originals": "s3://team/loom/originals/globex/x/w2"})
    instance_absorb._check_bucket_objects(found, said.append)
    assert probed == ["s3://team/loom/originals/globex/x/w2"]
    assert said == [
        "  4 rows name objects under s3://team/loom/originals: each object the catalog or "
        "the offloads name is copied into this deployment's bucket (s3://central/loom/originals) "
        "before its row lands, and every row names its place there"
    ]


@dataclass
class _U:
    """One unit of a table's absorb, as the source and this deployment hold it."""

    source: tuple[int, int]  # the source's tally of the orgs' rows now
    final: tuple[int, int] | None = None  # the same read with FINAL, when merges changed it
    parts: str = "p"  # the source's part set now
    mark: int = 5  # the highest block number or mutation version of its parts now
    record: str | None = None  # None, "same" (its parts now), "was" (others), "fewer" (orgs)
    unsealed: bool = False  # the record's pass left its sealed values out
    was_mark: int = 5  # the mark the record holds
    was_tally: tuple[int, int] = (0, 0)  # the tally the record holds
    held: bool = True  # the source holds rows of the orgs there
    exists: bool = True  # the source holds the partition
    here_all: bool = False  # every row of it is here already


def _absorb_units(
    monkeypatch: pytest.MonkeyPatch,
    committed: bool,
    units: dict[str, _U],
    orgs: tuple[str, ...] = ("globex",),
    table_name: str = "memory",
    sealed: cc.Sealed | None = None,
    reseal: Any = None,
    appended: frozenset[str] = frozenset(),
) -> dict[str, list[str]]:
    """Drive one table's absorb over `units`, by partition id: what it copied from the
    source, attached here, recorded and deleted here; `sealed`, the table's sealed columns,
    which a pass converts with `reseal` (None: without the source's sealing root)."""
    src = object()
    out: dict[str, list[str]] = {"copied": [], "attached": [], "recorded": [], "dropped": []}
    if sealed is not None:
        out["unsealed"] = []  # the units recorded as copied without the secret

    def command(sql: str, parameters: Any = None, **kw: Any) -> None:
        if "ATTACH PARTITION" in sql:
            out["attached"].append(parameters["p"])

    dst = argparse.Namespace(command=command)
    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    a = cc.Absorb(endpoint, endpoint, list(orgs), "r", "absorb:d:*", reseal)
    a.after_copy = frozenset(absorb_objects.CH_TABLES)
    fewer = cc.Absorb(endpoint, endpoint, list(orgs[:1]), "r", "absorb:d:*", None).org_set
    a.committed = committed
    a.appended = appended
    table = move_ch.Table(table_name, "ReplacingMergeTree", (), "toYYYYMM(created_at)")

    def now(pid: str) -> move_ch.Partition:
        return move_ch.Partition(pid, units[pid].parts, 1, 1, False, units[pid].mark)

    def was(pid: str) -> str:
        u = units[pid]
        mark = cc.UNSEALED if u.unsealed else ""
        if u.record == "same":
            return cc.unit_parts(a.org_set + mark, {pid: now(pid)})
        if u.record == "fewer":
            return cc.unit_parts(fewer + mark, {pid: now(pid)})
        then = move_ch.Partition(pid, "older", 1, 1, False, u.was_mark)
        return cc.unit_parts(a.org_set + mark, {pid: then})

    staged: list[str] = []

    def stage_checked(self: Any, pid: str, staging: str) -> tuple[int, tuple[int, int]]:
        out["copied"].append(pid)
        staged.append(pid)
        return units[pid].source[0], units[pid].final or units[pid].source

    def org_tally(client: Any, db: str, t: Any, orgs: Any, part: str, **kw: Any) -> tuple[int, int]:
        u = units[part]
        return (u.final or u.source) if kw.get("final") else u.source

    monkeypatch.setattr(
        move_ch, "partitions", lambda c, db, t: {p: now(p) for p, u in units.items() if u.exists}
    )
    monkeypatch.setattr(
        cc,
        "_org_partitions",
        lambda c, db, t, orgs, extra: {p: 1 for p, u in units.items() if u.held},
    )
    monkeypatch.setattr(cc, "org_tally", org_tally)

    def record(d: Any, a: Any, t: Any, pid: str, sets: str, tally: Any) -> None:
        out["recorded"].append(pid)
        if cc.UNSEALED in sets:
            out["unsealed"].append(pid)

    monkeypatch.setattr(cc, "record", record)
    monkeypatch.setattr(move_ch, "create_staging", lambda *a: "staging")
    monkeypatch.setattr(cc._Unit, "_stage_checked", stage_checked)
    monkeypatch.setattr(cc, "_staged_partitions", lambda *a: [staged[-1]])
    monkeypatch.setattr(cc._Unit, "_landed", lambda self, staging, part: units[part].here_all)
    monkeypatch.setattr(cc._Unit, "_drop_ours", lambda self, pid: out["dropped"].append(pid))
    done = {p: cc.Done(was(p), *u.was_tally) for p, u in units.items() if u.record}
    unit = cc._Unit(a, src, dst, table, table, sealed)
    unit.absorb(done, cc.TableReport(table_name))
    return {k: sorted(v) for k, v in out.items()}


@pytest.mark.parametrize(
    "table_name",
    ["memory_projection_failures", "memory_extraction_queue", *cc.consolidate_people.COLUMNS],
)
def test_a_rename_copies_progress_even_when_only_a_rewritten_field_changed(
    monkeypatch: pytest.MonkeyPatch, table_name: str
) -> None:
    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    a = cc.Absorb(endpoint, endpoint, ["west"], "r", "absorb:d:*", None, source_org="acme")
    table = move_ch.Table(table_name, "MergeTree", (), "")
    dst = argparse.Namespace(command=lambda sql: None)
    unit = cc._Unit(a, None, dst, table, table, None)
    parts = {"all": move_ch.Partition("all", "first", 1, 1, False, 1)}
    done: dict[str, cc.Done] = {}
    if table_name == "speaker_erasure_items":
        # A live pass can have staged the same parts with confirmable previews.
        done[move_ch.WHOLE] = cc.Done(cc.unit_parts(a.org_set, parts), 1, 7)

    def record(dst: Any, run: Any, table: str, pid: str, sets: str, tally: Any) -> None:
        done[pid] = cc.Done(sets, *tally)

    monkeypatch.setattr(cc, "record", record)
    monkeypatch.setattr(move_ch, "partitions", lambda *args: parts)
    monkeypatch.setattr(cc, "_org_partitions", lambda *args: {"all": 1})
    monkeypatch.setattr(move_ch, "create_staging", lambda *args: "staging")
    monkeypatch.setattr(cc._Unit, "_kept", lambda self, pid: (1, 7))
    monkeypatch.setattr(cc._Unit, "_copy", lambda self, pid, staging: (1, (1, 7)))
    report = cc.TableReport(table_name)
    unit.absorb(done, report)
    unit.absorb(done, report)
    assert report.rows == 1
    parts["all"] = move_ch.Partition("all", "mutated", 1, 1, False, 2)
    unit.absorb(done, report)
    assert report.rows == 2


_TOKENS = cc.Sealed({"github_token_enc": "code-repo-token"})


def test_a_pass_with_the_source_s_secret_copies_again_the_units_one_without_it_left_unsealed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pass without the source's sealing root writes a sealed column empty; the tally
    leaves rewritten columns out, so a later pass with the secret finds the unit unchanged
    and would keep it, with the tokens never landing."""
    units = {
        "unsealed": _U((3, 7), record="same", was_tally=(3, 7), unsealed=True),
        "sealed": _U((3, 7), record="same", was_tally=(3, 7)),
    }
    secret = lambda purpose, value: value  # noqa: E731 — a resealer that opens every value
    got = _absorb_units(
        monkeypatch, False, units, table_name="code_repos", sealed=_TOKENS, reseal=secret
    )
    assert got["copied"] == got["dropped"] == got["recorded"] == ["unsealed"]
    assert got["unsealed"] == []
    # Without the secret the record keeps saying so; a unit copied with it stands as it is.
    got = _absorb_units(monkeypatch, False, units, table_name="code_repos", sealed=_TOKENS)
    assert got["copied"] == []
    assert got["unsealed"] == []  # nothing recorded again: both read as their records
    # Once the Postgres copy committed, the orgs are served here and no unit is copied
    # over: the unit keeps how it was copied, and the pass goes on, naming the table, so a
    # rerun with the secret after a later failure resumes too.
    capsys.readouterr()
    got = _absorb_units(
        monkeypatch, True, units, table_name="code_repos", sealed=_TOKENS, reseal=secret
    )
    assert got["copied"] == got["dropped"] == got["recorded"] == []
    said = capsys.readouterr().out
    assert "code_repos: an earlier pass copied unsealed without the source's sealing root" in said
    assert "set those credentials again here" in said


def test_a_unit_kept_by_a_pass_without_the_secret_keeps_the_mark_of_its_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A merge moved the part set; the orgs' rows read as recorded, so only the record moves on.
    units = {
        "sealed": _U((3, 7), record="was", was_tally=(3, 7)),
        "unsealed": _U((3, 7), record="was", was_tally=(3, 7), unsealed=True),
    }
    got = _absorb_units(monkeypatch, False, units, table_name="code_repos", sealed=_TOKENS)
    assert got["copied"] == []
    assert got["recorded"] == ["sealed", "unsealed"]
    assert got["unsealed"] == ["unsealed"]


def test_a_unit_whose_source_only_merged_or_expired_rows_stands_after_the_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A merge collapses a ReplacingMergeTree's versions, which a read with FINAL does not
    see, and a TTL deletes rows: the source's tally changes with no write, and no part
    takes a number above the mark."""
    units = {
        "unchanged": _U((3, 7), record="same", was_tally=(3, 7)),
        "renamed": _U((3, 7), record="was", was_tally=(3, 7)),
        "merged": _U((2, 5), final=(3, 7), record="was", was_tally=(3, 7)),
        "expired": _U((1, 2), mark=4, record="was", was_tally=(3, 7)),
        "dropped-by-ttl": _U((0, 0), record="was", was_tally=(3, 7), held=False, exists=False),
    }
    got = _absorb_units(monkeypatch, True, units)
    assert got == {
        "copied": [],
        "attached": [],
        "recorded": ["dropped-by-ttl", "expired", "merged", "renamed"],
        "dropped": [],
    }
    # Before the commit the units whose rows changed are copied over what was attached; a
    # merged one reads as recorded and stands.
    got = _absorb_units(monkeypatch, False, units)
    assert got["copied"] == got["dropped"] == ["dropped-by-ttl", "expired"]


def test_an_appended_unit_whose_orgs_rows_all_expired_stands_after_the_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TTL that drops whole parts takes the orgs' rows of a day while the stopped source's
    views still append their org '' marks there: the orgs hold no rows of the partition, its
    mark rose, and the unit stands as one with a row left does."""
    units = {"20261201": _U((0, 0), mark=9, record="was", was_mark=5, was_tally=(3, 7), held=False)}
    got = _absorb_units(
        monkeypatch,
        True,
        units,
        table_name="agent_spend_hourly",
        appended=frozenset({"agent_spend_hourly"}),
    )
    assert got == {"copied": [], "attached": [], "recorded": ["20261201"], "dropped": []}
    # In a table no view appends to, a mark past the record is a write of the source's.
    with pytest.raises(cc.Diverged, match="20261201"):
        _absorb_units(monkeypatch, True, units, table_name="agent_spend_hourly")


def test_a_unit_whose_source_took_other_orgs_rows_and_merged_stands_after_the_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stopped source's refreshable views still append their org '' marks each minute,
    which raise the partition's mark, and its merges collapse the orgs' rows: read with
    FINAL they are as recorded, so the unit stands and is recorded again."""
    units = {"202612": _U((2, 5), final=(1, 3), mark=9, record="was", was_mark=5, was_tally=(1, 3))}
    got = _absorb_units(monkeypatch, True, units, table_name="agent_cost_rollup_daily")
    assert got == {"copied": [], "attached": [], "recorded": ["202612"], "dropped": []}


def test_a_roll_up_unit_whose_rows_expired_while_its_views_appended_stands_after_the_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stopped source's views append their org '' marks each minute, which raise the
    partition's mark, while a TTL deletes some of the orgs' rows: the tally moved and so
    did the mark, though the source wrote none of the orgs' rows."""
    units = {"202612": _U((1, 2), mark=9, record="was", was_mark=5, was_tally=(3, 7))}
    roll_up = "agent_cost_rollup_daily"
    got = _absorb_units(monkeypatch, True, units, table_name=roll_up, appended=frozenset({roll_up}))
    assert got == {"copied": [], "attached": [], "recorded": ["202612"], "dropped": []}
    # A table no view appends to is written by the source's own processes alone.
    with pytest.raises(cc.Diverged):
        _absorb_units(monkeypatch, True, units, table_name=roll_up)


@pytest.mark.parametrize(
    "tally", [(4, 9), (3, 8)], ids=["a row of the orgs more", "a row of theirs changed"]
)
def test_a_roll_up_unit_written_with_the_orgs_rows_after_the_commit_refuses(
    monkeypatch: pytest.MonkeyPatch, tally: tuple[int, int]
) -> None:
    """The views' marks hide no write of the orgs' rows: a fold or an insert of theirs
    leaves as many rows or more."""
    units = {"202612": _U(tally, mark=9, record="was", was_mark=5, was_tally=(3, 7))}
    roll_up = "agent_cost_rollup_daily"
    with pytest.raises(cc.Diverged, match=f"{roll_up}: .* in 202612 changed since"):
        _absorb_units(monkeypatch, True, units, table_name=roll_up, appended=frozenset({roll_up}))


def test_the_tables_a_refreshable_view_appends_to_are_read_from_each_view() -> None:
    views = re.findall(r"CREATE MATERIALIZED VIEW .*?;", SCHEMA.read_text(), re.S)
    targets = {m.groups() for v in views if (m := re.search(r"\bAPPEND TO (\w+)\.(\w+)", v))}
    rows = [("loom", v) for v in views if " APPEND TO " in v]
    client = argparse.Namespace(query=lambda sql: argparse.Namespace(result_rows=rows))
    for database in ("loom", "loom_telemetry"):
        want = {t for db, t in targets if db == database}
        assert want and move_ch.appended_tables(client, database) == want, database


@pytest.mark.parametrize(
    "unit",
    [
        _U((4, 9), mark=6, record="was", was_tally=(3, 7)),  # an insert since the copy
        _U((2, 5), mark=9, record="was", was_tally=(3, 7)),  # a mutation (a delete) since
        _U((0, 0), mark=9, record="was", was_tally=(3, 7), held=False),  # every row deleted
        _U((2, 5)),  # a content unit the run that committed did not copy: written since
    ],
    ids=["insert", "mutation", "deleted", "unrecorded"],
)
def test_a_unit_the_source_wrote_to_after_the_commit_refuses_and_copies_nothing(
    monkeypatch: pytest.MonkeyPatch, unit: _U
) -> None:
    units = {"new": _U((2, 5), record="same", was_tally=(1, 1)), "diverged": unit}
    with pytest.raises(cc.Diverged, match="memory: .* in diverged changed since the Postgres"):
        _absorb_units(monkeypatch, True, units)
    got = _absorb_units(monkeypatch, False, units)
    assert "diverged" in got["copied"] or not unit.held


def test_a_late_unit_lands_beside_what_this_deployment_wrote_since_the_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sign-in here between the Postgres commit and the sign-in links' unit writes a link
    of the orgs: the source's rows join it, and nothing here is deleted. A staged partition
    whose every row is here already (a run stopped between its attach and its record) is
    recorded and not attached again."""
    units = {"202611": _U((2, 5)), "202612": _U((3, 7), here_all=True)}
    got = _absorb_units(monkeypatch, True, units, table_name="sso_links")
    assert got == {
        "copied": ["202611", "202612"],
        "attached": ["202611"],
        "recorded": ["202611", "202612"],
        "dropped": [],
    }
    # Before the commit, a late unit replaces what an earlier pass attached of the orgs.
    got = _absorb_units(monkeypatch, False, units, table_name="sso_links")
    assert got["attached"] == got["dropped"] == ["202611", "202612"]


def test_a_unit_recorded_for_other_orgs_diverges_after_the_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    units = {"p1": _U((5, 9), record="fewer", was_tally=(3, 7))}
    with pytest.raises(cc.Diverged):
        _absorb_units(monkeypatch, True, units, ("acme", "globex"))


def test_a_write_raises_a_partition_s_mark_and_a_merge_or_ttl_does_not() -> None:
    def p(pid: str, mark: int) -> move_ch.Partition:
        return move_ch.Partition(pid, "x", 1, 1, False, mark)

    rec = cc.unit_parts("o", {"1": p("1", 5), "2": p("2", 8)})
    assert rec.split("/")[0] == "o" and rec.endswith("/1:5,2:8")
    whole = move_ch.WHOLE
    assert not cc.wrote_since(rec, {"1": p("1", 5), "2": p("2", 8)}, whole)
    assert not cc.wrote_since(rec, {"1": p("1", 3)}, whole)  # a partition expired whole
    assert cc.wrote_since(rec, {"1": p("1", 6), "2": p("2", 8)}, whole)
    # A partition the record lacks counts once it holds the orgs' rows, not before: until
    # then it holds only other orgs' rows.
    now = {"1": p("1", 5), "2": p("2", 8), "3": p("3", 1)}
    assert cc.wrote_since(rec, now, whole, {"3"})
    assert not cc.wrote_since(rec, now, whole, {"1"})
    # One the record names counts after its rows of the orgs are gone (a delete).
    assert cc.wrote_since(rec, {"1": p("1", 5), "2": p("2", 9)}, whole, {"1"})
    one = cc.unit_parts("o", {"2": p("2", 8)})
    assert not cc.wrote_since(one, {"1": p("1", 99), "2": p("2", 8)}, "2")
    assert cc.wrote_since(one, {"2": p("2", 9)}, "2")
    assert not cc.wrote_since(one, {}, "2")


def test_a_unit_copied_whole_spans_the_source_partitions_that_hold_the_orgs_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A table partitioned on the source and not here (a deployment moved to Postgres
    beside one created under it) is one unit. Another org's write to a partition without
    the orgs' rows changes neither the part set its read is checked by nor, once the
    Postgres copy committed, its record; a TTL in one with them leaves the copy standing,
    and a write there refuses."""
    parts = {"acme": ("a", 5), "initech": ("i", 5)}  # part set, mark

    def partitions(*a: Any) -> dict[str, move_ch.Partition]:
        return {p: move_ch.Partition(p, s, 1, 1, False, m) for p, (s, m) in parts.items()}

    monkeypatch.setattr(move_ch, "partitions", partitions)
    monkeypatch.setattr(cc, "_org_partitions", lambda c, db, t, orgs, extra: {"acme": 3})
    monkeypatch.setattr(
        cc, "org_tally", lambda *a, **kw: (3, 7) if parts["acme"][0] == "a" else (2, 5)
    )
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cc, "record", lambda d, a, t, pid, sets, tally: recorded.append((pid, sets))
    )
    endpoint = move_ch.Endpoint("x", "loom", lambda: None, "server")
    a = cc.Absorb(endpoint, endpoint, ["acme"], "r", "absorb:d:*", None)
    a.committed = True
    there = move_ch.Table("namespaces", "ReplacingMergeTree", (), "org")
    unit = cc._Unit(
        a, object(), object(), there, dataclasses.replace(there, partition_key=""), None
    )
    assert not unit.by_partition
    read = unit._source_parts(None)
    done = {move_ch.WHOLE: cc.Done(cc.unit_parts(a.org_set, {"acme": partitions()["acme"]}), 3, 7)}

    parts["initech"] = ("i2", 9)
    assert unit._source_parts(None) == read
    unit.absorb(done, cc.TableReport("namespaces"))
    assert recorded == []

    parts["acme"] = ("a2", 5)  # a TTL merge: new parts, no higher mark
    assert unit._source_parts(None) != read
    unit.absorb(done, cc.TableReport("namespaces"))
    ((pid, sets),) = recorded
    assert pid == move_ch.WHOLE and sets.endswith("/acme:5")

    parts["acme"] = ("a3", 6)
    with pytest.raises(cc.Diverged, match=r"namespaces: .* in \* changed since"):
        unit.absorb(done, cc.TableReport("namespaces"))


def test_a_unit_copied_before_an_org_appeared_is_copied_again_when_it_holds_that_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source took on globex between passes of an absorb of every org it holds. Each
    unit's record names the orgs of the pass that copied it, so the same parts are judged
    by their tally over this run's orgs: one holding globex's rows is copied again, one
    without them is recorded for this run's orgs and left as it is."""
    units = {
        "holds-globex": _U((5, 9), record="fewer", was_tally=(3, 7)),
        "acme-alone": _U((3, 7), record="fewer", was_tally=(3, 7)),
    }
    got = _absorb_units(monkeypatch, False, units, ("acme", "globex"))
    assert got["copied"] == got["dropped"] == ["holds-globex"]
    assert got["recorded"] == ["acme-alone", "holds-globex"]


def test_an_absorb_leaves_the_grants_to_sql_users_behind() -> None:
    """A grant names a ClickHouse user, which this deployment's ClickHouse may hold under the
    same name for someone else: neither copy carries the grants."""
    assert "sql_access" in cc.NOT_CARRIED
    assert "sql_access" in cp.LEFT_BEHIND


def test_an_absorb_leaves_the_term_statistics_behind_with_their_org_ids() -> None:
    """The statistics and the org lists are keyed by the numeric org ids of the source's
    content directory, which no absorb copies: the same id can be another org's here, so a
    copied row could replace that org's, or add to its sums."""
    engine, key = _org_tables()["content_term_stats"]
    assert engine == "ReplacingMergeTree" and key.lstrip("(").startswith("org_id")
    assert "content_term_stats" in cc.NOT_CARRIED
    engine, key = _org_tables()["content_org_lists"]
    assert engine == "AggregatingMergeTree" and key.lstrip("(").startswith("org_id")
    assert "content_org_lists" in cc.NOT_CARRIED
    assert {"content_orgs", "content_namespaces"} <= set(cp.LEFT_BEHIND)


def test_an_absorb_leaves_the_entity_records_behind_as_an_export_does() -> None:
    """A record's match and person keys are hashes under the source's entity hash key, which
    no absorb carries, and no record holds the values in clear: a copied record would join
    none written here, and a person erasure here would not match its person keys. The
    export leaves them behind, and so does the absorb: a record comes back when its origin
    writes its key here again."""
    from server.cli import instance_export

    assert "entity_records" in cc.NOT_CARRIED
    assert "entity_records" in {kind for kind, _, _ in instance_export._LEFT_BEHIND}
    # Their alias rows are keyed by org and address, no deployment key, and are copied.
    assert "address_aliases" in _org_tables()
    assert "address_aliases" not in cc.NOT_CARRIED
    # So are the pairs, which hold admins' decisions: a user erasure finds the pairs its
    # user wrote or revoked by name, and no step reads a decided pair's person keys, which
    # stay under the source's key.
    assert "entity_pairs" in _org_tables()
    assert "entity_pairs" not in cc.NOT_CARRIED


def test_the_plan_names_the_sealed_tables_the_absorb_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the source's sealing root the plan names the tables whose credentials stay
    behind: those the absorb copies, never a deployment's own key table, which no absorb
    copies with the secret or without it."""
    copied = {"knowledge_sources": object(), "memory": object()}
    monkeypatch.setattr(cc, "org_tables", lambda src, database: copied)
    monkeypatch.setattr(cc, "org_tally", lambda *args: (0, None))
    sealed = {"knowledge_sources", "entity_hash_key", "knowledge_hold_key"}
    monkeypatch.setattr(cc, "sealed_columns", lambda: dict.fromkeys(sealed))
    lines: list[str] = []
    source = argparse.Namespace(database="loom", describe="team-a")
    request = instance_absorb.Request(clickhouse="https://h")
    instance_absorb._plan(None, source, ["acme"], request, False, lines.append, sli=None)
    (held,) = [line for line in lines if "without the source's sealing root" in line]
    assert held.endswith("the credentials in knowledge_sources")


class _KeptClient:
    """A `clickhouse_connect` client's `query`, `command` and `insert` over a `KeptCH`."""

    def __init__(self, kept: KeptCH) -> None:
        self.kept = kept

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        rows = asyncio.run(self.kept.query_all(sql, parameters or {}, settings=settings))
        return argparse.Namespace(result_rows=[tuple(r.values()) for r in rows])

    def command(self, sql: str, parameters: Any = None, settings: Any = None) -> None:
        # `KeptCH.execute` ignores settings, and a mutation not waited for ends with its
        # process.
        if (sync := (settings or {}).get("mutations_sync")) is not None:
            sql += f" SETTINGS mutations_sync = {sync}"
        asyncio.run(self.kept.execute(sql, parameters or {}))

    def insert(self, table: str, rows: list[list[Any]], column_names: list[str], **_: Any) -> None:
        asyncio.run(
            self.kept.insert(table, [dict(zip(column_names, r, strict=True)) for r in rows])
        )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_an_abandon_deletes_the_absorbs_own_records_and_no_others(tmp_path: Path) -> None:
    """On clickhouse-local: `forget_units` deletes the absorb's units alone, so an abandon
    run again finds its orgs and its mark; `forget_absorb` its record, its mark and its
    claim, and `_forget_move` its move row here. Another absorb's rows stay, and the
    abandoned one is listed no more."""
    kept = KeptCH(
        tmp_path,
        ddl("move_partitions"),
        ddl("deployment_moves"),
        "INSERT INTO loom.move_partitions (move_id, table_name, partition_id, source_parts) "
        "VALUES ('absorb:d:*', 'memory', 'all', 'p1'), "
        """('absorb:d:*', '', 'orgs', '["acme"]'), """
        """('absorb:d:*', '', 'claim', '["acme","sandbox"]'), """
        """('absorb:d2:beta', 'memory', 'all', 'p2'), """
        """('absorb:d2:beta', '', 'orgs', '["beta"]'), """
        """('absorb:d2:beta', '', 'claim', '["beta"]')""",
        "INSERT INTO loom.deployment_moves (move_id, role, source, state, updated_at) VALUES "
        "('absorb:d:*', 'target', 'http://team-a:8123/loom', 'copying', '2030-01-01 00:00:00'), "
        "('absorb:d2:beta', 'target', 'http://team-b:8123/loom', 'copying', "
        "'2030-01-01 00:00:00')",
    )
    client = _KeptClient(kept)
    assert [a.key for a in absorbs_here.unlanded_in(client, "loom")] == [
        "absorb:d2:beta",
        "absorb:d:*",
    ]
    # The mark, written first, is no unit, and every pass of the absorb refuses while it
    # stands; another absorb is not marked.
    cc.mark_abandon(client, "loom", "absorb:d:*")
    assert set(cc.recorded(client, "loom", "absorb:d:*")) == {("memory", "all"), cc.ORGS_RECORD}
    assert cc.abandon_begun(client, "loom", "absorb:d:*")
    assert not cc.abandon_begun(client, "loom", "absorb:d2:beta")
    cc.forget_units(client, "loom", "absorb:d:*")
    assert set(cc.recorded(client, "loom", "absorb:d:*")) == {cc.ORGS_RECORD}
    assert cc.abandon_begun(client, "loom", "absorb:d:*")
    assert cc.begun_absorbs(client, "loom", "absorb:d:") == {"absorb:d:*": ["acme", "sandbox"]}
    instance_absorb._forget_move(client, "loom", "absorb:d:*")
    cc.forget_absorb(client, "loom", "absorb:d:*")
    assert cc.recorded(client, "loom", "absorb:d:*") == {}
    assert not cc.abandon_begun(client, "loom", "absorb:d:*")
    assert absorbs_here.unlanded_in(client, "loom") == [
        absorbs_here.Unlanded("absorb:d2:beta", ("beta",), "http://team-b:8123/loom")
    ]
    assert instance_absorb._move_row(client, "loom", "absorb:d:*", "target") is None
    assert instance_absorb._move_row(client, "loom", "absorb:d2:beta", "target") is not None
    assert set(cc.recorded(client, "loom", "absorb:d2:beta")) == {("memory", "all"), cc.ORGS_RECORD}


_MOVE_ROW = (
    "INSERT INTO loom.deployment_moves (move_id, role, target, state, updated_at) VALUES "
    "('{key}', '{role}', 'http://team-{to}:8123/loom', '{state}', '2030-01-0{day} 00:00:00')"
)


_DIRECTORY_ROW = (
    "INSERT INTO loom.org_directory (org, state, created_at, updated_at, version) VALUES "
    "('{org}', '{state}', now64(3), now64(3), {version})"
)


def test_a_source_before_the_table_of_moves_was_never_moved() -> None:
    """The moved-away check runs before the source's version check, so a source of an
    older build may hold no `deployment_moves`: it was never moved. Any other failure of
    the read is raised."""

    class Src:
        def __init__(self, error: str) -> None:
            self.error = error

        def query(self, sql: str, parameters: object = None) -> object:
            raise RuntimeError(self.error)

    instance_absorb._refuse_moved_away(Src("Code: 60. Unknown table"), "loom", None, "loom")
    with pytest.raises(RuntimeError, match="Code: 241"):
        instance_absorb._refuse_moved_away(Src("Code: 241. Memory limit"), "loom", None, "loom")


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_an_absorb_refuses_stores_their_deployment_moved_away_from(tmp_path: Path) -> None:
    """On clickhouse-local: stores `loom deployment move` moved away from hold the copy of
    the move's time, so an absorb from them is refused, naming where the deployment went;
    a move whose source was released since refuses nothing. So is a source whose every org
    an absorb into another deployment took, unless that absorb landed here, where
    `_refuse_taken_on` judges it. Another deployment's absorb under that key is refused,
    and the pass says both serve the orgs this absorb brought, in place of the advice to
    absorb from that deployment."""
    source = _KeptClient(KeptCH(tmp_path / "source", ddl("deployment_moves")))
    here = _KeptClient(KeptCH(tmp_path / "here", ddl("deployment_moves"), ddl("move_partitions")))
    instance_absorb._refuse_moved_away(source, "loom", here, "loom")
    source.command(_MOVE_ROW.format(key="absorb:d:*", role="source", to="b", state="moved", day=1))
    with pytest.raises(
        instance_absorb.AbsorbRefused,
        match=r"^an absorb into http://team-b:8123/loom took every org of the source at "
        r"2030-01-01T00:00:00.000Z: its stores hold their copy of that time, and that "
        r"deployment serves them. Absorb from that deployment's stores$",
    ):
        instance_absorb._refuse_moved_away(source, "loom", here, "loom")
    here.command(_MOVE_ROW.format(key="absorb:d:*", role="target", to="b", state="moved", day=1))
    instance_absorb._refuse_moved_away(source, "loom", here, "loom")
    # Another deployment's absorb under the key that landed here: both serve the orgs.
    source.command(_MOVE_ROW.format(key="absorb:d:*", role="source", to="c", state="moved", day=4))
    with pytest.raises(instance_absorb.AbsorbRefused) as refused:
        instance_absorb._refuse_moved_away(source, "loom", here, "loom")
    cc.record_orgs(here, "loom", "absorb:d:*", ["acme", "sandbox"])
    endpoint = argparse.Namespace(database="loom")
    checked = instance_absorb._Checked(
        (source, endpoint),
        (here, endpoint),
        None,
        "d",
        [],
        instance_absorb._Telemetry(None, None),
    )  # type: ignore[arg-type]
    both = (
        "an absorb into http://team-c:8123/loom took every org of the source at "
        "2030-01-04T00:00:00.000Z: its stores hold their copy of that time, and that "
        "deployment serves them. An absorb brought acme, sandbox here as well: keep each org "
        "on one deployment, and delete it on the other with org.delete"
    )
    # A pass keyed for one org reads the orgs the `*` absorb that landed here brought.
    for key in ("absorb:d:*", "absorb:d:acme"):
        assert str(instance_absorb._taken_elsewhere(checked, key, refused.value)) == both, key
    source.command(_MOVE_ROW.format(key="absorb:d:*", role="source", to="b", state="moved", day=5))
    source.command(_MOVE_ROW.format(key="move-1", role="source", to="c", state="moved", day=2))
    with pytest.raises(
        instance_absorb.AbsorbRefused,
        match=r"^the source moved to http://team-c:8123/loom at 2030-01-02T00:00:00.000Z: its "
        "stores hold its copy of that time. Absorb from the stores it moved to$",
    ):
        instance_absorb._refuse_moved_away(source, "loom", here, "loom")
    source.command(_MOVE_ROW.format(key="move-1", role="source", to="c", state="released", day=3))
    instance_absorb._refuse_moved_away(source, "loom", here, "loom")


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_refusal_says_both_serve_only_the_orgs_the_source_still_served(tmp_path: Path) -> None:
    """On clickhouse-local: of the absorbs of the source that landed here, a refusal of a
    source taken elsewhere says both deployments serve the orgs of those that landed
    before the source's row of it was written and whose fence the source does not hold.
    acme landed before the move and the source holds no fence of it (a landing whose fence
    was never written): the move carried it, and both serve it. globex landed before the
    move with its `copied` fence on the source, which refused it until an admin
    reactivated it in the source's directory; initech landed after the move, from the
    stores the source moved to. The source's other orgs keep the refusal's own advice, the
    first 20 named, and those served here are not among them. Fails when `_served_from`
    counts every absorb that landed here, or skips an org reactivated behind its fence, or
    when the both-serve advice drops the rest or advises an org served here."""
    source = _KeptClient(KeptCH(tmp_path / "source", ddl("deployment_moves"), ddl("org_directory")))
    here = _KeptClient(KeptCH(tmp_path / "here", ddl("deployment_moves"), ddl("move_partitions")))
    endpoint = argparse.Namespace(database="loom")
    checked = instance_absorb._Checked(
        (source, endpoint),
        (here, endpoint),
        None,
        "d",
        [],
        instance_absorb._Telemetry(None, None),
    )  # type: ignore[arg-type]
    for org, day in (("acme", 1), ("globex", 1), ("initech", 6)):
        key = f"absorb:d:{org}"
        here.command(_MOVE_ROW.format(key=key, role="target", to="b", state="moved", day=day))
        cc.record_orgs(here, "loom", key, [org])
    source.command(
        _MOVE_ROW.format(key="absorb:d:globex", role="source", to="b", state="copied", day=1)
    )
    source.command(_DIRECTORY_ROW.format(org="globex", state="suspended", version=1))
    source.command(_MOVE_ROW.format(key="move-1", role="source", to="c", state="moved", day=2))
    with pytest.raises(instance_absorb.AbsorbRefused) as refused:
        instance_absorb._refuse_moved_away(source, "loom", here, "loom")
    assert isinstance(refused.value, instance_absorb._Taken)
    assert str(instance_absorb._taken_elsewhere(checked, "absorb:d:*", refused.value)) == (
        "the source moved to http://team-c:8123/loom at 2030-01-02T00:00:00.000Z: its "
        "stores hold its copy of that time. An absorb brought acme here as well: keep each "
        "org on one deployment, and delete it on the other with org.delete"
    )

    # The source's other orgs keep the refusal's own advice: no absorb brought hooli here.
    # globex behind its fence and initech landed since are served here: not advised.
    def holding(*orgs: str) -> Any:
        return instance_absorb._Checked(
            (source, endpoint),
            (here, endpoint),
            None,
            "d",
            ["acme", "globex", "initech", *orgs],
            instance_absorb._Telemetry(None, None),
        )  # type: ignore[arg-type]

    assert str(instance_absorb._taken_elsewhere(holding("hooli"), "absorb:d:*", refused.value)) == (
        "the source moved to http://team-c:8123/loom at 2030-01-02T00:00:00.000Z: its "
        "stores hold its copy of that time. An absorb brought acme here as well: keep each "
        "org on one deployment, and delete it on the other with org.delete. For hooli: "
        "Absorb from the stores it moved to"
    )
    many = [f"org{n:02}" for n in range(21)]
    assert str(instance_absorb._taken_elsewhere(holding(*many), "absorb:d:*", refused.value)) == (
        "the source moved to http://team-c:8123/loom at 2030-01-02T00:00:00.000Z: its "
        "stores hold its copy of that time. An absorb brought acme here as well: keep each "
        "org on one deployment, and delete it on the other with org.delete. For "
        f"{', '.join(many[:20])} …: Absorb from the stores it moved to"
    )
    # globex reactivated behind its fence: the move carried it active.
    source.command(_DIRECTORY_ROW.format(org="globex", state="active", version=2))
    assert str(instance_absorb._taken_elsewhere(checked, "absorb:d:*", refused.value)) == (
        "the source moved to http://team-c:8123/loom at 2030-01-02T00:00:00.000Z: its "
        "stores hold its copy of that time. An absorb brought acme, globex here as well: "
        "keep each org on one deployment, and delete it on the other with org.delete"
    )
    # With acme fenced too and globex suspended again, nothing is served twice: the
    # refusal keeps its own advice.
    source.command(_DIRECTORY_ROW.format(org="globex", state="suspended", version=3))
    source.command(
        _MOVE_ROW.format(key="absorb:d:acme", role="source", to="b", state="copied", day=1)
    )
    assert str(instance_absorb._taken_elsewhere(checked, "absorb:d:*", refused.value)) == (
        "the source moved to http://team-c:8123/loom at 2030-01-02T00:00:00.000Z: its "
        "stores hold its copy of that time. Absorb from the stores it moved to"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_landing_that_raced_another_deployments_fence_says_both_serve(tmp_path: Path) -> None:
    """On clickhouse-local: a landing that passed its last check just before an absorb into
    team-c fenced the source under the same key recorded after that fence. The fence
    refused it, saying both deployments serve the orgs, and a rerun says so again: the
    landing read the source before the fence, whatever the two times. Fails when
    `_served_from` judges such a landing by its time alone."""
    source = _KeptClient(KeptCH(tmp_path / "source", ddl("deployment_moves")))
    here = _KeptClient(KeptCH(tmp_path / "here", ddl("deployment_moves"), ddl("move_partitions")))
    endpoint = argparse.Namespace(database="loom")
    checked = instance_absorb._Checked(
        (source, endpoint),
        (here, endpoint),
        None,
        "d",
        [],
        instance_absorb._Telemetry(None, None),
    )  # type: ignore[arg-type]
    here.command(_MOVE_ROW.format(key="absorb:d:*", role="target", to="b", state="moved", day=5))
    cc.record_orgs(here, "loom", "absorb:d:*", ["acme"])
    source.command(_MOVE_ROW.format(key="absorb:d:*", role="source", to="c", state="moved", day=4))
    with pytest.raises(instance_absorb.AbsorbRefused) as refused:
        instance_absorb._refuse_moved_away(source, "loom", here, "loom")
    assert isinstance(refused.value, instance_absorb._Taken)
    assert str(instance_absorb._taken_elsewhere(checked, "absorb:d:*", refused.value)) == (
        "an absorb into http://team-c:8123/loom took every org of the source at "
        "2030-01-04T00:00:00.000Z: its stores hold their copy of that time, and that "
        "deployment serves them. An absorb brought acme here as well: keep each org on one "
        "deployment, and delete it on the other with org.delete"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_an_absorb_refuses_orgs_an_absorb_into_another_deployment_took(tmp_path: Path) -> None:
    """On clickhouse-local: an absorb into team-b took acme from the source, which serves
    its other orgs (its row there reads `copied`), so team-b serves acme: a pass naming it
    is refused, one of the source's other orgs is not. An absorb of every org that left
    some behind took those the source suspended in its directory. An absorb that landed
    here refuses nothing; another deployment's absorb under its key does."""
    source = _KeptClient(KeptCH(tmp_path / "source", ddl("deployment_moves"), ddl("org_directory")))
    here = _KeptClient(KeptCH(tmp_path / "here", ddl("deployment_moves")))
    held = ["acme", "globex", "initech"]
    checked = instance_absorb._Checked(
        (source, argparse.Namespace(database="loom")),
        (here, argparse.Namespace(database="loom")),
        None,
        "d",
        held,
        instance_absorb._Telemetry(None, None),
    )
    source.command(
        "INSERT INTO loom.org_directory (org, state, created_at, updated_at, version) VALUES "
        "('globex', 'active', now64(3), now64(3), 1), "
        "('initech', 'suspended', now64(3), now64(3), 1)"
    )
    instance_absorb._refuse_absorbed_elsewhere(checked, held)
    source.command(
        _MOVE_ROW.format(key="absorb:d:acme", role="source", to="b", state="copied", day=1)
    )
    instance_absorb._refuse_absorbed_elsewhere(checked, ["globex", "initech"])
    with pytest.raises(
        instance_absorb.AbsorbRefused,
        match=r"^an absorb into http://team-b:8123/loom took acme from the source at "
        r"2030-01-01T00:00:00.000Z, and that deployment serves them: absorb them from its "
        r"stores, or name the source's other orgs with --org$",
    ):
        instance_absorb._refuse_absorbed_elsewhere(checked, ["acme", "globex"])
    source.command(_MOVE_ROW.format(key="absorb:d:*", role="source", to="b", state="copied", day=2))
    instance_absorb._refuse_absorbed_elsewhere(checked, ["globex"])
    with pytest.raises(
        instance_absorb.AbsorbRefused,
        match=r"^an absorb into http://team-b:8123/loom took the orgs the source suspended "
        r"at 2030-01-02T00:00:00.000Z, and that deployment serves them: leave initech out with "
        r"--org naming the source's other orgs, or absorb them from that deployment's "
        r"stores$",
    ):
        instance_absorb._refuse_absorbed_elsewhere(checked, ["globex", "initech"])
    for key in ("absorb:d:acme", "absorb:d:*"):
        here.command(_MOVE_ROW.format(key=key, role="target", to="b", state="moved", day=3))
    instance_absorb._refuse_absorbed_elsewhere(checked, held)
    # Another deployment's absorb of acme under the key that landed here: its row names it.
    source.command(
        _MOVE_ROW.format(key="absorb:d:acme", role="source", to="c", state="copied", day=4)
    )
    with pytest.raises(instance_absorb.AbsorbRefused, match=r"^an absorb into http://team-c"):
        instance_absorb._refuse_absorbed_elsewhere(checked, ["acme", "globex"])


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_first_pass_another_deployment_s_claim_refuses_leaves_no_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """d2's absorb claimed sandbox here between the checks of a first pass of every org of
    d's source and that pass's claim. The pass, which reads d2's claim once its own is
    written, deletes its own and refuses: no absorb of d's whole source reads as begun, so
    a run of some of its orgs is not sent to it. Once d2's absorb landed it names nothing
    here, and the pass claims and records its orgs, deleting the directory row a start gave
    each under its lease once it read their directory and admin rows again: until it lands
    no write here finds their row (`consolidate_ch.STARTED`)."""
    kept = KeptCH(
        tmp_path,
        ddl("move_partitions"),
        ddl("deployment_moves"),
        ddl("org_directory"),
        ddl("org_admins"),
        "INSERT INTO loom.org_directory (org, origin, version) VALUES "
        "('acme', 'config', 1), ('sandbox', 'config', 1), ('hooli', 'config', 1)",
        "INSERT INTO loom.move_partitions (move_id, table_name, partition_id, source_parts) "
        """VALUES ('absorb:d2:sandbox', '', 'claim', '["sandbox"]')""",
        "INSERT INTO loom.deployment_moves (move_id, role, source, state, updated_at) VALUES "
        "('absorb:d2:sandbox', 'target', 'http://team-b:8123/loom', 'copying', "
        "'2030-01-01 00:00:00')",
    )
    client = _KeptClient(kept)
    monkeypatch.setattr(instance_absorb, "_target_checks", lambda *args, **kwargs: None)
    endpoint = move_ch.Endpoint("team-a", "loom", lambda: None, "server")
    checked = instance_absorb._Checked(
        (FakeClient(), endpoint),
        (client, endpoint),
        None,
        "d",
        ["acme", "sandbox"],
        instance_absorb._Telemetry(None, None),
    )
    landing = instance_absorb._Landing(checked, ["acme", "sandbox"], "absorb:d:*", None, None)  # type: ignore[arg-type]

    def directory() -> list[tuple[str, int]]:
        return [
            (r["org"], r["version"])
            for r in asyncio.run(
                kept.query_all("SELECT org, version FROM loom.org_directory ORDER BY org, version")
            )
        ]

    with (
        absorb_runner(monkeypatch, []) as runner,
        pytest.raises(instance_absorb.AbsorbRefused, match="names sandbox from deployment d2"),
    ):
        landing._track_orgs({}, False, lambda line: None)
    assert runner.steps == []  # refused before the orgs' leases
    assert cc.recorded(client, "loom", "absorb:d:*") == {}
    assert cc.begun_absorbs(client, "loom", "absorb:d:") == {}
    # Refused before its checks passed: nothing deleted.
    assert directory() == [("acme", 1), ("hooli", 1), ("sandbox", 1)]
    instance_absorb._refuse_beside_whole(checked)
    d2 = absorbs_here.Unlanded("absorb:d2:sandbox", ("sandbox",), "http://team-b:8123/loom")
    assert absorbs_here.unlanded_in(client, "loom") == [d2] and d2.deployment == "d2"
    kept.create(
        "INSERT INTO loom.deployment_moves (move_id, role, source, state, updated_at) VALUES "
        "('absorb:d2:sandbox', 'target', 'http://team-b:8123/loom', 'moved', "
        "'2030-01-01 00:01:00')"
    )
    assert absorbs_here.unlanded_in(client, "loom") == []
    lines: list[str] = []
    with absorb_runner(monkeypatch, []) as runner:
        landing._track_orgs({}, False, lines.append)
    assert runner.steps[:2] == ["take org-directory:acme", "take org-directory:sandbox"]
    assert cc.recorded_orgs(cc.recorded(client, "loom", "absorb:d:*")) == ["acme", "sandbox"]
    # The start's rows of the two orgs, and no other org's, named by the pass.
    assert directory() == [("hooli", 1)]
    assert lines == [
        "  deleted the directory row a start gave orgs 'acme', 'sandbox' here: org.update "
        "and org.admin.add refuse them until the absorb lands them or lets them go"
    ]
    own = absorbs_here.Unlanded("absorb:d:*", ("acme", "sandbox"), "")
    assert absorbs_here.unlanded_in(client, "loom") == [own]
    # The claim is no unit of what the passes recorded.
    assert set(cc.recorded(client, "loom", "absorb:d:*")) == {cc.ORGS_RECORD}


def test_the_reads_that_decide_an_org_is_new_here_see_what_other_replicas_took(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absorb's check once its claim is written must see another absorb's claim and the
    rows an import wrote through another replica, and so must the server's read of the
    absorbs not landed. Each decides, so none reads through the query condition cache."""
    from server.core import ch

    sent: list[dict[str, Any]] = []

    class Client:
        def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
            sent.append(dict(settings or {}))
            return argparse.Namespace(result_rows=[])

    class Server:
        async def query_all(self, sql: str, **kw: Any) -> list[Any]:
            assert ch.sequential_reads_active()
            return []

    monkeypatch.setattr(cc, "org_tables", lambda client, database: {"memory": None})
    client = Client()
    cc.held_orgs(client, "loom", ["acme"])
    cc.held_rows(client, "loom", ["acme"])
    cc.begun_absorbs(client, "loom", absorbs_here.ABSORB_PREFIX)
    absorbs_here.unlanded_in(client, "loom")
    assert len(sent) == 6 and all(s["select_sequential_consistency"] == 1 for s in sent)
    assert all(s.items() >= ch.decision_settings().items() for s in sent)
    assert asyncio.run(absorbs_here.unlanded(Server(), ["acme"])) == {}


@pytest.mark.parametrize("table", ["decision_mining", "decision_mining_spend"])
def test_mined_uploads_keep_their_queue_and_spend_under_the_same_id(table: str) -> None:
    from uuid import uuid4

    from server.knowledge.domain.mining import uploads_source_id

    row = {"org": "west", "namespace": "team", "source_id": uploads_source_id("acme", "team")}
    cc._rename_fields(table, row, "acme", {})
    assert row["source_id"] == uploads_source_id("west", "team")
    with pytest.raises(move_ch.MoveRefused, match="unknown upload"):
        cc._rename_fields(table, row, "acme", {})
    row["source_id"] = registered = str(uuid4())
    cc._rename_fields(table, row, "acme", {})
    assert row["source_id"] == registered


@pytest.mark.parametrize("documents", [False, True])
def test_reverse_links_need_the_matching_forward_address(documents: bool) -> None:
    from types import SimpleNamespace

    from server.knowledge.domain import addresses, document_links

    def scoped(org: str) -> int:
        if documents:
            return document_links.target_key(org, "team", "doc")
        return addresses.key(org, "doc")

    required = {scoped("acme")}

    class Source:
        def query(self, sql: str, parameters: dict[str, Any], settings: dict[str, Any]) -> Any:
            assert parameters["org"] == "acme" and set(parameters["keys"]) <= required
            assert len(parameters["keys"]) <= 1000
            assert settings["select_sequential_consistency"] == 1
            assert "IN {keys:Array(UInt64)}" in sql
            return SimpleNamespace(result_rows=[(scoped("acme"), "team", "doc")])

    args = Source(), "loom", "acme", "west", required
    assert cc._link_ids(*args, documents=documents) == {scoped("acme"): scoped("west")}
    required.update(range(1, 2002))
    with pytest.raises(move_ch.MoveRefused, match="no matching forward"):
        cc._link_ids(*args, documents=documents)


def test_link_target_checks_validate_both_ends_before_the_copy() -> None:
    from server.knowledge.domain import addresses

    row = {"from_key": 0, "to_key": addresses.key("acme", "doc"), "to_address": "doc"}
    cc._rewrite_links(None, "loom", "link_target_checks", "acme", "west", [row])
    assert row["to_key"] == addresses.key("west", "doc")
    with pytest.raises(move_ch.MoveRefused, match="mismatched destination"):
        cc._rewrite_links(None, "loom", "link_target_checks", "acme", "west", [row])


def test_category_links_follow_the_display_name_during_a_rename() -> None:
    import hashlib
    from types import SimpleNamespace

    def digest(org: str, name: str) -> str:
        return hashlib.sha256(f"{org}\x00team\x00{name}".encode()).hexdigest()[:32]

    old = digest("acme", "summary")
    categories = [("team", old, "Summary")]
    links = [("team", old)]

    class Source:
        def query(self, sql: str, parameters: dict[str, Any], settings: dict[str, Any]) -> Any:
            assert parameters == {"org": "acme"}
            assert settings["select_sequential_consistency"] == 1
            return SimpleNamespace(result_rows=links if "memory_categories" in sql else categories)

    args = Source(), "loom", "acme", "west"
    cc.check_category_links(*args)
    assert cc.category_ids(*args) == {("team", old): digest("west", "Summary")}
    links.append(("another", old))
    with pytest.raises(move_ch.MoveRefused, match="missing category"):
        cc.check_category_links(*args)
    categories.append(("team", old, "summary"))
    with pytest.raises(move_ch.MoveRefused, match="ambiguous"):
        cc.category_ids(*args)
    categories[:] = [("team", "different", "Summary")]
    with pytest.raises(move_ch.MoveRefused, match="does not match"):
        cc.category_ids(*args)


def test_rename_checks_the_original_audit_hash_and_preserves_the_event() -> None:
    from server.observability import audit

    event = audit.audit_row("memory.set", "acme", "team", "alice", {"org": "acme"})
    row = {**event, "org": "west"}
    cc._rename_fields("audit_log", row, "acme", {})
    assert audit.row_matches_hash(row)
    assert row["subject"] == event["subject"]
    assert row["row_hash"] != event["row_hash"]
    with pytest.raises(move_ch.MoveRefused, match="audit hash"):
        cc._rename_fields("audit_log", {**event, "actor": "other", "org": "west"}, "acme", {})


@pytest.mark.parametrize("projection", ["memory_expiry_mirror", "sensitivity_facts_owed"])
def test_renamed_retries_cannot_write_the_original_org(projection: str) -> None:
    import json

    key = ["acme", "team", "agent", "-", "-", "acme"]
    data = {"items": [[key, 1, "delete"]]} if projection == "memory_expiry_mirror" else {"key": key}
    row = {"org": "west", "projection": projection, "payload": json.dumps(data), "status": "active"}
    cc._rename_fields("memory_projection_failures", row, "acme", {})
    key[0] = "west"
    assert json.loads(row["payload"]) == data
    with pytest.raises(move_ch.MoveRefused, match="another org"):
        cc._rename_fields("memory_projection_failures", row, "acme", {})


def test_renamed_extraction_replays_in_the_new_org_only() -> None:
    payload = {"org": "acme", "messages": [{"role": "user", "content": "acme"}]}
    row = {"org": "west", "payload": json.dumps(payload)}
    cc._rename_fields("memory_extraction_queue", row, "acme", {})
    assert json.loads(row["payload"]) == {**payload, "org": "west"}
    with pytest.raises(move_ch.MoveRefused, match="another org"):
        cc._rename_fields("memory_extraction_queue", row, "acme", {})


@pytest.mark.parametrize("table", ["shared", "shared_versions"])
def test_rename_preserves_a_promotion_source_with_slashes(table: str) -> None:
    entry = "team/agent/user/session/acme/path"
    row: dict[str, Any] = {"org": "west", "namespace": "team", "promoted_from": ["acme/" + entry]}
    cc._rename_fields(table, row, "acme", {})
    assert row["promoted_from"] == ["west/" + entry]
    with pytest.raises(move_ch.MoveRefused, match="another scope"):
        cc._rename_fields(table, row, "acme", {})


def test_renamed_fence_race_names_the_destination_copy() -> None:
    src = _Source(["acme"], {}, moved="moved", target="other")
    fence = instance_absorb._Fence(
        (src, "loom"), (_Here(["west"]), "loom"), ["acme"], directory=True
    )
    with pytest.raises(instance_absorb.AbsorbRefused, match="absorbed acme as west") as conflict:
        fence.write({**_LANDED, "move_id": "absorb:d1:*=acme=west"}, ["acme"])
    assert "org.delete" not in str(conflict.value)


@pytest.mark.parametrize("live", [False, True])
def test_an_unrelated_or_unfinished_copy_cannot_fence_a_suspended_org(
    monkeypatch: pytest.MonkeyPatch,
    live: bool,
) -> None:
    src = _Source(["initech", "hooli"], {"hooli": "suspended"})
    if live:
        monkeypatch.setattr(cc, "begun_absorbs", lambda *args: {"absorb:d1:hooli": ["hooli"]})
    _fence(src, ["initech"], here=("hooli",))
    assert src.inserts["deployment_moves"][0]["state"] == "copied"


def test_the_plan_says_no_document_check_here_matches_a_copied_keyed_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the absorb's plan leaves out that a copied audit row naming a document by a
    keyed hash keeps the source's root secret's value, which no document check here
    matches, and that the team's checks run on the source before the absorb."""
    monkeypatch.setattr(cc, "org_tables", lambda client, database: {})
    said: list[str] = []
    source = SimpleNamespace(database="loom", describe="the team's ClickHouse")
    request = SimpleNamespace(source_root="root", live=False)
    instance_absorb._plan(None, source, ["acme"], request, False, said.append, sli=None)
    text = " ".join(line.strip() for line in said)
    assert "no document check here matches it" in text
    assert "run the document checks the team needs on the source before the absorb" in text
