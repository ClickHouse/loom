"""The record of the legal holds under the Postgres authority
(`server/knowledge/store/pg_legal_holds.py`): a hold write inserts its ClickHouse row and
then records it with one upsert that replaces only an older version; the ClickHouse
authority sends Postgres nothing; a hold's free text is recorded as JSON text and read
back byte for byte; the write-back after a ClickHouse restore inserts only the recorded
rows ClickHouse lacks or holds at an older version; the first boot's step records each
hold's newest row a page at a time; and a target is recorded as `[kind, value, source_id]`
whether a handler built the row or the driver read it. The statements run on both stores
in tests/integration/test_restore_reconcile.py."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

import pytest

from server import boot
from server.core import boot_copies, pg
from server.core.ch import sequential_reads_active
from server.erasure.store import org_deletions
from server.knowledge.app import legal_holds_boot
from server.knowledge.app.legal_holds_boot import Behind, Brought
from server.knowledge.store import legal_holds as store
from server.knowledge.store import pg_legal_holds
from tests.unit.ch_fake import RecordingCH
from tests.unit.schema_ddl import column_names

ORG, NS = "acme", "legal"
PLACED = datetime(2026, 12, 3, 9, 30)
STEP = "heads_copied:legal_holds"
# The targets of `_hold`, as the record stores them.
TARGETS = json.dumps([["source", "weekly-planning", "id-1"], ["document", "doc://a.md", ""]])


def _hold(no: int, *, version: int, state: str = "active", org: str = ORG) -> dict[str, Any]:
    """A whole loom.legal_holds row, as a handler writes it."""
    return {
        "org": org,
        "namespace": NS,
        "hold_no": no,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "state": state,
        "reason": "Matter 2026-14",
        "targets": [("source", "weekly-planning", "id-1"), ("document", "doc://a.md", "")],
        "placed_by": "human:ana@acme.com",
        "placed_at": PLACED,
        "updated_by": "human:ana@acme.com",
        "updated_at": PLACED,
        "released_by": "",
        "released_at": None,
        "erased_at": None,
        "version": version,
    }


def _read(row: dict[str, Any]) -> dict[str, Any]:
    """`row` as the driver reads it from ClickHouse: each target, a named tuple of the
    table, comes back as a mapping."""
    names = ("kind", "value", "source_id")
    return row | {"targets": [dict(zip(names, t, strict=True)) for t in row["targets"]]}


class FakePG:
    """`pg.fetch`: each statement recorded with its arguments, beside the ClickHouse
    stand-in's inserts in `events`, and answered with `rows`."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.rows: list[Any] = []

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.events.append("postgres")
        self.calls.append((sql, args))
        return self.rows

    def stored(self) -> dict[str, Any]:
        """The one row the last upsert bound, as Postgres returns it: each column's
        value."""
        _, args = self.calls[-1]
        return {c: values[0] for c, values in zip(pg_legal_holds.COLUMNS, args, strict=True)}


class _CH:
    """The ClickHouse client of a hold write: its inserts, in `events`."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.events.append("clickhouse")
        self.inserted.append((table, rows))


@pytest.fixture
def events() -> list[str]:
    return []


@pytest.fixture
def fake_pg(monkeypatch: pytest.MonkeyPatch, events: list[str]) -> FakePG:
    fake = FakePG(events)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fake.fetch)
    return fake


def test_the_record_holds_every_column_of_the_clickhouse_row() -> None:
    assert sorted(pg_legal_holds.COLUMNS) == sorted(column_names("legal_holds"))


def test_a_hold_write_inserts_then_records_with_one_guarded_upsert(
    fake_pg: FakePG, events: list[str]
) -> None:
    """Fails when a hold write under the Postgres authority leaves no record, records
    before ClickHouse took the row, or can replace a newer recorded version."""
    ch, row = _CH(events), _hold(7, version=41)
    asyncio.run(store.write(row, ch=ch))  # type: ignore[arg-type]
    assert ch.inserted == [("loom.legal_holds", [row])]
    assert events == ["clickhouse", "postgres"]
    ((sql, args),) = fake_pg.calls
    assert " INSERT INTO loom.legal_holds AS h (org, namespace, hold_no, " in sql
    assert "ON CONFLICT (org, namespace, hold_no) DO UPDATE SET " in sql
    assert sql.endswith(" WHERE EXCLUDED.version > h.version RETURNING 1")
    updated = dict(re.findall(r"(\w+) = EXCLUDED\.(\w+)", sql))
    written = [c for c in pg_legal_holds.COLUMNS if c not in pg_legal_holds.KEY]
    assert updated == {c: c for c in written}  # the newer row replaces every column
    assert fake_pg.stored()["version"] == 41 and fake_pg.stored()["hold_no"] == 7
    assert args[0] == [ORG]  # `$1`, the orgs the statement reads the deletions of


def test_the_upsert_records_nothing_for_an_org_whose_deletion_left_its_stop_wait(
    fake_pg: FakePG, events: list[str]
) -> None:
    """Fails when the statement that records a hold can write a row the org's deletion
    no longer deletes: it reads the org's deletion and writes in one statement, under a
    share lock the step that ends the stop wait waits for. The statement runs against
    Postgres in tests/integration/test_restore_reconcile.py."""
    asyncio.run(store.write(_hold(7, version=41), ch=_CH(events)))  # type: ignore[arg-type]
    ((sql, _),) = fake_pg.calls
    assert sql.startswith(
        "WITH deleting AS MATERIALIZED (SELECT org, step FROM loom.org_deletions "
        "WHERE org = ANY($1::text[]) FOR SHARE) INSERT INTO loom.legal_holds AS h ("
    )
    assert pg_legal_holds.COLUMNS[0] == "org"  # what `$1` binds
    guard = re.search(r"WHERE NOT EXISTS \(SELECT 1 FROM deleting d WHERE (.+?)\) ON CONFLICT", sql)
    assert guard is not None
    writable = sorted(re.findall(r"'(\w+)'", guard.group(1)))
    assert guard.group(1) == "d.org = k.org AND d.step NOT IN ('wait', 'cancelled')"
    assert writable == sorted([org_deletions.WAIT, org_deletions.CANCELLED])


def test_a_target_is_recorded_as_one_shape_from_a_handler_and_from_the_driver(
    fake_pg: FakePG, events: list[str]
) -> None:
    """Fails when a row read from ClickHouse, whose targets the driver hands as mappings,
    is recorded in another shape than the row a handler built, or is read back as
    anything but (kind, value, source_id)."""
    built = _hold(7, version=41)
    asyncio.run(store.record([built]))
    from_handler = fake_pg.stored()
    asyncio.run(store.record([_read(built)]))
    from_driver = fake_pg.stored()
    assert from_handler["targets"] == from_driver["targets"] == TARGETS
    assert from_handler == from_driver
    fake_pg.rows = [from_driver]
    assert asyncio.run(pg_legal_holds.page(pg_legal_holds.FIRST, 10)) == [built]


def test_the_clickhouse_authority_sends_postgres_nothing(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    async def refuse(sql: str, *args: Any) -> list[Any]:
        raise AssertionError(f"a Postgres statement under the ClickHouse authority: {sql}")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    for name in ("fetch", "fetchrow", "fetchval", "execute"):
        monkeypatch.setattr(pg, name, refuse)
    ch, row = _CH(events), _hold(7, version=41)
    asyncio.run(store.write(row, ch=ch))  # type: ignore[arg-type]
    asyncio.run(store.record([row]))
    assert ch.inserted == [("loom.legal_holds", [row])] and events == ["clickhouse"]


def test_text_postgres_cannot_store_as_text_is_recorded_and_read_back_byte_for_byte(
    fake_pg: FakePG, events: list[str]
) -> None:
    """Fails when a hold whose matter name, subject or target holds a NUL or a lone
    surrogate is refused or recorded changed: the record stores them as JSON text."""
    row = _hold(7, version=41) | {
        "reason": "Matter\x002026 \ud800",
        "placed_by": "human:a\x00na@acme.com",
        "targets": [("document", "doc://a\x00b.md", ""), ("source", "plan\udfff", "id-1")],
        "released_at": datetime(2026, 12, 4, 10, 0, 0, 250000),
    }
    asyncio.run(store.write(row, ch=_CH(events)))  # type: ignore[arg-type]
    stored = fake_pg.stored()
    for column in ("reason", "targets", "placed_by", "updated_by", "released_by"):
        assert not pg.unstorable(stored[column]), column
        assert json.loads(stored[column]) is not None
    assert stored["placed_at"] == PLACED.replace(tzinfo=UTC) and stored["erased_at"] is None
    fake_pg.rows = [stored]
    assert asyncio.run(pg_legal_holds.page(pg_legal_holds.FIRST, 10)) == [row]
    sql, args = fake_pg.calls[-1]
    assert "WHERE (org, namespace, hold_no) > ($1, $2, $3) ORDER BY org, namespace, hold_no" in sql
    assert args == ("", "", 0, 10)


def test_a_record_write_that_fails_fails_the_hold_write_after_its_insert(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> None:
    """Fails when a hold write answers success with no record: the caller repeats the
    call, and the ClickHouse row it follows stays."""

    async def down(sql: str, *args: Any) -> list[Any]:
        raise ConnectionError("postgres unreachable")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", down)
    ch, row = _CH(events), _hold(7, version=41)
    with pytest.raises(ConnectionError):
        asyncio.run(store.write(row, ch=ch))  # type: ignore[arg-type]
    assert ch.inserted == [("loom.legal_holds", [row])]


def test_each_bound_version_is_one_probe_of_the_records_primary_key(fake_pg: FakePG) -> None:
    """Fails when a page of versions can be compared by one read of the whole record:
    each key reads at most one row by the record's whole primary key, in a lateral read
    Postgres runs once a key, so a page costs the same whatever the record holds."""
    fake_pg.rows = [{"org": ORG, "namespace": NS, "hold_no": 2}]
    versions = [(ORG, NS, 1, 10), (ORG, NS, 2, 20)]
    assert asyncio.run(pg_legal_holds.behind(versions)) == {(ORG, NS, 2)}
    ((sql, args),) = fake_pg.calls
    assert sql.startswith(
        "SELECT k.org, k.namespace, k.hold_no FROM unnest($1::text[], $2::text[], "
        "$3::integer[], $4::bigint[]) AS k(org, namespace, hold_no, version) LEFT JOIN LATERAL ("
    )
    probe = re.search(r"LEFT JOIN LATERAL \((.+)\) h ON true ", sql)
    assert probe is not None
    assert probe.group(1).startswith("SELECT r.version FROM loom.legal_holds r WHERE ")
    assert probe.group(1).endswith(" LIMIT 1")  # what keeps the read one probe a key
    assert tuple(re.findall(r"r\.(\w+) = k\.\1", probe.group(1))) == pg_legal_holds.KEY
    assert sql.count("loom.legal_holds") == 1  # no other read of the record
    assert " WHERE (h.version IS NULL OR h.version < k.version) AND NOT EXISTS (" in sql
    assert args == ([ORG, ORG], [NS, NS], [1, 2], [10, 20])
    assert asyncio.run(pg_legal_holds.behind([])) == set() and len(fake_pg.calls) == 1


def test_no_hold_is_behind_for_an_org_the_upsert_records_nothing_for(fake_pg: FakePG) -> None:
    """Fails when the read of the holds the record is behind on can answer a key the
    upsert would not write: both leave out an org whose deletion has left its stop wait,
    under one condition, so the levelling and a reconcile count the holds they record.
    The statements run against Postgres in tests/integration/test_restore_reconcile.py."""
    asyncio.run(pg_legal_holds.behind([(ORG, NS, 1, 10)]))
    asyncio.run(pg_legal_holds.record([_hold(1, version=10)]))
    (behind, _), (record, _) = fake_pg.calls
    condition = "d.org = k.org AND d.step NOT IN ('wait', 'cancelled')"
    assert behind.endswith(
        f" AND NOT EXISTS (SELECT 1 FROM loom.org_deletions d WHERE {condition})"
    )
    assert f"WHERE NOT EXISTS (SELECT 1 FROM deleting d WHERE {condition}) ON CONFLICT" in record


# ---- the write-back after a ClickHouse restore ----


def _recorded(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> list[Any]:
    """The record holds `rows`: `pg_legal_holds.page` answers them past its key. The keys
    each page was asked past."""
    asked: list[Any] = []

    async def page(after: tuple[str, str, int], limit: int) -> list[dict[str, Any]]:
        asked.append(after)
        return [r for r in rows if (r["org"], r["namespace"], r["hold_no"]) > after][:limit]

    monkeypatch.setattr(pg_legal_holds, "page", page)
    return asked


@pytest.mark.parametrize("apply", [True, False])
def test_the_write_back_inserts_only_the_recorded_rows_clickhouse_is_behind_on(
    monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    """Fails when the write-back inserts a hold ClickHouse holds at the recorded version,
    leaves out one it lacks or holds older, writes on a dry run, or reads the versions
    past a cache."""
    rows = [
        _hold(1, version=10),
        _hold(2, version=20, state="released"),
        _hold(3, version=30),
        _hold(4, version=40),
    ]
    _recorded(monkeypatch, rows)
    sequential: list[bool] = []

    def joined(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        sequential.append(sequential_reads_active())
        answer = {1: (0, ""), 2: (15, "active"), 3: (25, "active")}  # 4 is held at 40
        return [
            {"org": o, "namespace": n, "hold_no": no, "have": answer[no][0], "state": answer[no][1]}
            for o, n, no, _ in params["keys"]
            if no in answer
        ]

    ch = RecordingCH().on("max(version) AS have", joined)
    found = asyncio.run(legal_holds_boot.write_back(ch, apply=apply))
    (statement,) = ch.statements("max(version) AS have")
    assert statement.sql.endswith("WHERE h.have < r.recorded SETTINGS join_use_nulls = 0")
    assert "FINAL" not in statement.sql  # every stored version counts
    assert statement.params == {
        "keys": [(ORG, NS, 1, 10), (ORG, NS, 2, 20), (ORG, NS, 3, 30), (ORG, NS, 4, 40)]
    }
    assert sequential == [True]
    assert ch.inserted("loom.legal_holds") == (rows[:3] if apply else [])
    assert found == Brought(
        4,
        [
            Behind(ORG, NS, 1, "active", "ClickHouse lacks"),
            Behind(ORG, NS, 2, "released", "released since"),
            Behind(ORG, NS, 3, "active", "changed since"),
        ],
        tuple(rows[:3]),  # what a dry run reads as written back
    )


def test_the_write_back_reads_the_record_in_keyset_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_hold(no, version=no) for no in range(1, 6)]
    asked = _recorded(monkeypatch, rows)
    monkeypatch.setattr(boot_copies, "PAGE", 2)
    ch = RecordingCH().on("max(version) AS have", [])
    assert asyncio.run(legal_holds_boot.write_back(ch, apply=True)) == Brought(5, [])
    assert asked == [("", "", 0), (ORG, NS, 2), (ORG, NS, 4), (ORG, NS, 5)]
    assert ch.inserted("loom.legal_holds") == []


# ---- the first boot's step ----


class _Walked:
    """loom.legal_holds as `boot_copies.walk` reads it: the probe and the page answered
    from `rows` in key order, each row as the driver reads it (`_read`), a hold number
    compared as a number, as ClickHouse compares its UInt32 column with a bound String.
    Each read's parameters are recorded."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = sorted((_read(r) for r in rows), key=self._key)
        self.reads: list[tuple[str, dict[str, Any]]] = []

    @staticmethod
    def _key(row: dict[str, Any]) -> tuple[str, str, int]:
        return row["org"], row["namespace"], row["hold_no"]

    def _between(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        def bound(name: str) -> tuple[str, str, int] | None:
            if f"{name}0" not in params:
                return None
            return params[f"{name}0"], params[f"{name}1"], int(params[f"{name}2"])

        after, upto = bound("k"), bound("p")
        return [
            r
            for r in self.rows
            if (after is None or self._key(r) > after) and (upto is None or self._key(r) <= upto)
        ]

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        self.reads.append((sql, dict(params)))
        offset = int(re.search(r"LIMIT 1 OFFSET (\d+)", sql).group(1))  # type: ignore[union-attr]
        past = self._between(params)
        return dict(past[offset]) if len(past) > offset else None

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.reads.append((sql, dict(params)))
        return [dict(r) for r in self._between(params)]


class _Conn:
    """The connection a page's insert runs on: the rows each upsert bound, and the
    targets bound with them."""

    def __init__(self) -> None:
        self.recorded: list[tuple[str, str, int, int]] = []
        self.targets: list[str] = []

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        assert sql.endswith(" WHERE EXCLUDED.version > h.version RETURNING 1")
        bound = dict(zip(pg_legal_holds.COLUMNS, args, strict=True))
        keys = list(
            zip(*(bound[c] for c in ("org", "namespace", "hold_no", "version")), strict=True)
        )
        self.recorded.extend(keys)
        self.targets.extend(bound["targets"])
        return [1] * len(keys)


def _run_step(ch: Any, past: frozenset[str] = frozenset()) -> tuple[_Conn, int]:
    """Every page of the boot step over `ch`, as `mode_steps.run_once` runs them: the
    connection its inserts ran on and the pages read."""

    async def past_batches() -> frozenset[str]:
        return past

    async def run() -> tuple[_Conn, int]:
        step, conn, after, pages = legal_holds_boot.mode_step(ch, past_batches), _Conn(), None, 0
        while True:
            page = await step.page(after)
            pages += 1
            assert page.insert is not None
            await page.insert(conn)
            if page.last is None:
                return conn, pages
            after = page.last

    return asyncio.run(run())


def test_the_boot_step_is_registered_and_built_over_the_orgs_past_their_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the registered step is built over another reader than the deletion
    ledger's: a row recorded for an org past its batches outlives the org's deletion."""
    assert STEP in boot.MODE_STEPS
    assert list(boot.MODE_STEPS).index(STEP) > list(boot.MODE_STEPS).index(
        "heads_copied:record_schemas"
    )
    built: list[tuple[Any, ...]] = []
    monkeypatch.setattr(legal_holds_boot, "mode_step", lambda *args: built.append(args) or "step")
    ch = object()
    assert boot.MODE_STEPS[STEP](ch, None) == "step"  # type: ignore[arg-type]
    ((client, reader),) = built
    assert client is ch and reader is org_deletions.past_batches


def test_the_boot_step_records_each_hold_once_across_a_page_inside_one_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page that ends inside a namespace reads a hold twice or leaves one
    out: the walk binds its cursor's hold number as a String, 9 on one side of a page and
    10 on the other, and the cursor carries it as a number."""
    monkeypatch.setattr(boot_copies, "PAGE", 3)
    ch = _Walked([_hold(no, version=100 + no) for no in range(1, 13)])
    conn, pages = _run_step(ch)
    assert conn.recorded == [(ORG, NS, no, 100 + no) for no in range(1, 13)]
    assert conn.targets == [TARGETS] * 12
    assert pages == 5  # four of three holds, and the empty tail
    cursors = [params.get("k2") for sql, params in ch.reads if " FINAL" in sql]
    assert cursors == [None, 3, 6, 9, 12]  # the fourth starts past hold 9 and reads 10 to 12
    assert all("FROM loom.legal_holds FINAL" in sql for sql, _ in ch.reads if "LIMIT 1" not in sql)


def test_the_boot_step_leaves_out_an_org_past_its_batches() -> None:
    """Fails when the step records a row the org's deletion would no longer delete."""
    rows = [_hold(1, version=11), _hold(1, version=12, org="gone"), _hold(2, version=14)]
    conn, _ = _run_step(_Walked(rows), frozenset({"gone"}))
    assert conn.recorded == [(ORG, NS, 1, 11), (ORG, NS, 2, 14)]
    assert conn.targets == [TARGETS] * 2


@pytest.mark.parametrize("name", ["org", "namespace"])
def test_a_hold_whose_name_postgres_cannot_store_is_left_out_and_the_holds_past_it_recorded(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    fake_pg: FakePG,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when the first boot's copy, the copy after a Postgres restore or a pass's
    levelling stops at a hold of an org or namespace whose name Postgres cannot store,
    binds it in a statement, or passes over it without a word: the hold is left out as
    the registry copy leaves out such a namespace, named in an error line, and the holds
    past it, on its page and the next, are recorded."""
    odd = _hold(2, version=13) | {name: "aa\x00a"}  # sorts before every other key
    rows = [_hold(1, version=11), odd, _hold(3, version=15)]
    said = "the legal holds record skips {}/{} H-2: Postgres cannot store its name".format(
        *("aa\\x00a" if c == name else odd[c] for c in ("org", "namespace"))
    )
    monkeypatch.setattr(boot_copies, "PAGE", 2)
    with caplog.at_level(logging.ERROR, logger=legal_holds_boot.__name__):
        conn, pages = _run_step(_Walked(rows))
    assert conn.recorded == [(ORG, NS, 1, 11), (ORG, NS, 3, 15)]
    assert pages == 2 and [r.getMessage() for r in caplog.records] == [said]

    asked: list[tuple[str, str, int, int]] = []

    async def behind(versions: list[tuple[str, str, int, int]]) -> set[tuple[str, str, int]]:
        asked.extend(versions)
        return {v[:3] for v in versions}

    async def past_batches() -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(pg_legal_holds, "behind", behind)
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=legal_holds_boot.__name__):
        found = asyncio.run(legal_holds_boot.record_behind(_Walked(rows), past_batches, apply=True))
    assert found == Brought(2, [Behind(ORG, NS, 1, "active"), Behind(ORG, NS, 3, "active")])
    assert asked == [(ORG, NS, 1, 11), (ORG, NS, 3, 15)]
    bound = [dict(zip(pg_legal_holds.COLUMNS, args, strict=True)) for _, args in fake_pg.calls]
    assert [no for page in bound for no in page["hold_no"]] == [1, 3]
    assert [r.getMessage() for r in caplog.records] == [said]


def test_the_levelling_names_a_hold_it_cannot_record_once_and_a_reconcile_on_every_run(
    monkeypatch: pytest.MonkeyPatch, fake_pg: FakePG, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the levelling, which runs every pass of the release leg, writes the
    error line of a hold whose name Postgres cannot store on every pass, or when a run
    that is not a pass (a reconcile, which hands in no set of the holds named) writes it
    only once: the caller's set holds each hold named, and a hold in it is not named
    again."""
    odd = _hold(2, version=13) | {"namespace": "aa\x00a"}
    rows = [_hold(1, version=11), odd]

    async def behind(versions: list[tuple[str, str, int, int]]) -> set[tuple[str, str, int]]:
        return set()

    async def past_batches() -> frozenset[str]:
        return frozenset()

    def lines_of(**named: Any) -> int:
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger=legal_holds_boot.__name__):
            for _ in range(2):
                asyncio.run(
                    legal_holds_boot.record_behind(_Walked(rows), past_batches, apply=True, **named)
                )
        return len(caplog.records)

    monkeypatch.setattr(pg_legal_holds, "behind", behind)
    named: set[tuple[str, str, int]] = set()
    assert lines_of(named=named) == 1 and named == {(ORG, "aa\x00a", 2)}
    assert lines_of(named=named) == 0
    assert lines_of() == 2


def test_a_postgres_restore_records_only_the_rows_the_record_is_behind_on(
    monkeypatch: pytest.MonkeyPatch, fake_pg: FakePG
) -> None:
    """Fails when the copy after a Postgres restore writes a row the record holds at the
    ClickHouse version, records an org past its batches, writes on a dry run, or binds
    the targets the driver read in another shape than a hold write binds."""
    rows = [_hold(no, version=100 + no) for no in (1, 2, 3)] + [_hold(1, version=7, org="gone")]
    asked: list[list[tuple[str, str, int, int]]] = []

    async def behind(versions: list[tuple[str, str, int, int]]) -> set[tuple[str, str, int]]:
        asked.append(list(versions))
        return {(ORG, NS, 2), (ORG, NS, 3)} & {v[:3] for v in versions}

    async def past_batches() -> frozenset[str]:
        return frozenset({"gone"})

    monkeypatch.setattr(pg_legal_holds, "behind", behind)
    monkeypatch.setattr(boot_copies, "PAGE", 2)
    expected = Brought(3, [Behind(ORG, NS, 2, "active"), Behind(ORG, NS, 3, "active")])
    walked = _Walked(rows)
    assert (
        asyncio.run(legal_holds_boot.record_behind(walked, past_batches, apply=False)) == expected
    )
    assert fake_pg.calls == []  # a dry run sends no upsert
    asked.clear()
    assert asyncio.run(legal_holds_boot.record_behind(walked, past_batches, apply=True)) == expected
    assert [v for page in asked for v in page] == [(ORG, NS, no, 100 + no) for no in (1, 2, 3)]
    bound = [dict(zip(pg_legal_holds.COLUMNS, args, strict=True)) for _, args in fake_pg.calls]
    assert [no for page in bound for no in page["hold_no"]] == [2, 3]
    assert [targets for page in bound for targets in page["targets"]] == [TARGETS] * 2


def test_the_reconcile_prints_one_line_for_each_hold_behind() -> None:
    found = Brought(
        9,
        [
            Behind(ORG, NS, 4, "active", "ClickHouse lacks"),
            Behind(ORG, NS, 2, "released", "released since"),
        ],
    )
    assert legal_holds_boot.lines(found, "clickhouse", apply=False) == [
        "  legal holds: 2 of 9 recorded to write to ClickHouse "
        "(1 ClickHouse lacks, 1 released since, 0 changed since)",
        "    legal hold H-4: org acme, namespace legal, active, ClickHouse lacks",
        "    legal hold H-2: org acme, namespace legal, released, released since",
    ]
    assert legal_holds_boot.lines(Brought(9, []), "postgres", apply=True) == [
        "  legal holds: 0 of 9 in ClickHouse recorded in Postgres"
    ]
