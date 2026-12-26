"""`loom authority switch`: its steps and their order, step 5 and its copies, a run cut off
after Postgres took the authority, and `--abort`."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import authority_mover, authority_switch
from server.core import pg, pg_profile
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

DEPLOYMENT = "d-1"


@pytest.fixture
def cut_off(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, str]]:
    """ClickHouse records `migrating` at epoch 3 and Postgres `postgres` at epoch 4: the
    run stopped after step 5. Returns the authority records written to ClickHouse."""

    async def ch_record(_ch: Any, *, warn: bool = True) -> dict[str, Any]:
        return {"authority": "migrating", "epoch": 3, "deployment_id": DEPLOYMENT}

    async def pg_record() -> dict[str, Any]:
        return {"authority": "postgres", "epoch": 4, "deployment_id": DEPLOYMENT}

    written: list[tuple[str, int, str]] = []

    async def ch_write(
        _ch: Any, authority: str, epoch: int, deployment_id: str, *, quorum: bool = False
    ) -> None:
        assert quorum  # a replica that boots after the switch reads it
        written.append((authority, epoch, deployment_id))

    monkeypatch.setattr(authority_mover, "check_settings", lambda: None)
    monkeypatch.setattr(pg_profile, "ch_record_if_migrated", ch_record)
    monkeypatch.setattr(authority_switch, "_pg_record", pg_record)
    monkeypatch.setattr(pg_profile, "write_ch_record", ch_write)
    return written


async def test_a_dry_run_says_the_cut_off_switch_needs_apply(
    cut_off: list[tuple[str, int, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert await authority_switch.switch(object(), 4, apply=False, forget_deleted=False) == 0
    out = capsys.readouterr().out
    assert "ClickHouse still records `migrating`" in out
    assert "run again with --apply to finish the switch" in out
    assert cut_off == []


async def test_apply_records_postgres_in_clickhouse_at_postgres_epoch(
    cut_off: list[tuple[str, int, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert await authority_switch.switch(object(), 4, apply=True, forget_deleted=False) == 0
    assert cut_off == [("postgres", 4, DEPLOYMENT)]
    assert "the memory authority is Postgres (epoch 4)" in capsys.readouterr().out


class _Conn:
    """A Postgres session whose record is `held` (`migrating` for this deployment at epoch
    3), with empty step-5 tables, that records each statement and when its transaction
    commits."""

    def __init__(self, held: dict[str, Any] | None = None, events: list[str] | None = None):
        self.held = held or {"authority": "migrating", "epoch": 3, "deployment_id": DEPLOYMENT}
        self.sent: list[str] = []
        self.read: list[str] = []
        self.events = events if events is not None else []

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield
        self.events.append("commit")

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
        self.read.append(sql)
        return self.held

    async def fetchval(self, sql: str, *args: Any) -> bool:
        # The record's table exists; a step-5 table holds no row.
        return "to_regclass" in sql

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append(sql)
        self.events.append(sql.split(" SET ")[0] if sql.startswith("UPDATE") else sql[:6])
        return "INSERT 0 2" if sql.startswith("INSERT") else "UPDATE 2"


async def test_the_switch_takes_each_generation_and_the_floor_s_time_from_the_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pre-copy wrote each namespace's journal floor at its last head's seq and no
    revision: step 5 seeds the generations from the floors, dates them at the switch, and
    leaves the floors' rows to the copy."""
    conn = _Conn()

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_Conn]:
        yield conn

    async def none_copied(ch: Any, c: Any) -> int:
        return 0

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(authority_switch, "_copy_idempotency", none_copied)
    monkeypatch.setattr(authority_switch, "_copy_ledger", none_copied)
    counts = await authority_switch._switch_postgres(object(), DEPLOYMENT, 5, 3)
    assert counts == {"idempotency": 0, "erasure_ledger": 0, "scope_generations": 2}
    floor, generations = conn.sent[:2]
    assert floor == "UPDATE loom.memory_journal_floor SET through_at = now()"
    assert generations == (
        "INSERT INTO loom.scope_generations (org, scope, generation) "
        "SELECT org, namespace, through_seq FROM loom.memory_journal_floor"
    )
    assert not any("INTO loom.memory_journal_floor" in s for s in conn.sent)
    assert conn.sent[-1].startswith("UPDATE loom.authority SET authority = 'postgres'")


async def test_step_5_refuses_a_record_an_abort_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when step 5 switches a Postgres whose record an `--abort` moved to the thaw's
    epoch while the passes ran: ClickHouse records `clickhouse` there, and the flip would
    write `postgres` at the same epoch."""
    conn = _Conn({"authority": "migrating", "epoch": 4, "deployment_id": DEPLOYMENT})

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_Conn]:
        yield conn

    monkeypatch.setattr(pg, "dedicated", dedicated)
    with pytest.raises(authority_switch.Refused, match="--abort` undid this switch"):
        await authority_switch._switch_postgres(object(), DEPLOYMENT, 5, 3)
    assert conn.sent == []


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """ClickHouse records `migrating` at epoch 4, frozen by a switch whose Postgres records
    epoch 3; returns what the abort does, in order: Postgres's statements, its commits and
    ClickHouse's writes."""
    events: list[str] = []

    async def ch_record(_ch: Any, *, warn: bool = True) -> dict[str, Any]:
        return {"authority": "migrating", "epoch": 4, "deployment_id": DEPLOYMENT}

    async def ch_write(
        _ch: Any, authority: str, epoch: int, deployment_id: str, *, quorum: bool = False
    ) -> None:
        assert quorum
        events.append(f"clickhouse {authority} {epoch}")

    @contextlib.asynccontextmanager
    async def unlocked() -> AsyncIterator[None]:
        events.append("pass lock")
        yield

    async def quorum(_ch: Any, table: str) -> None:
        events.append(f"quorum {table}")

    monkeypatch.setattr(pg_profile, "ch_record_if_migrated", ch_record)
    monkeypatch.setattr(pg_profile, "write_ch_record", ch_write)
    monkeypatch.setattr(authority_mover, "pass_lock", unlocked)
    monkeypatch.setattr(authority_mover, "check_quorum", quorum)
    return events


def _session(monkeypatch: pytest.MonkeyPatch, conn: _Conn) -> None:
    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_Conn]:
        yield conn

    monkeypatch.setattr(pg, "dedicated", dedicated)


async def test_an_abort_moves_postgres_s_epoch_before_clickhouse_thaws(
    monkeypatch: pytest.MonkeyPatch, frozen: list[str]
) -> None:
    """Fails when an `--abort` writes ClickHouse's `clickhouse` record before Postgres's
    record commits at the thaw's epoch, or outside the pass lock: a step 5 beside it could
    then commit `postgres` and flip ClickHouse at the epoch the thaw took. Or when it moves
    Postgres's record before it checks the thaw's quorum: a thaw that then refused would
    leave the record moved and ClickHouse frozen."""
    conn = _Conn(events=frozen)
    _session(monkeypatch, conn)
    assert await authority_switch.abort(object()) == 0
    assert frozen == [
        "pass lock",
        "quorum loom.storage_authority",
        "UPDATE loom.authority",
        "commit",
        "clickhouse clickhouse 5",
    ]
    # Read locked, so a step 5 beside it waits for the commit and then finds the epoch moved.
    assert [q for q in conn.read if q.endswith("FROM loom.authority FOR UPDATE")]


async def test_an_abort_refuses_once_postgres_took_the_authority(
    monkeypatch: pytest.MonkeyPatch, frozen: list[str]
) -> None:
    """Fails when an `--abort` thaws ClickHouse after a step 5 committed `postgres`."""
    _session(monkeypatch, _Conn({"authority": "postgres", "epoch": 5, "deployment_id": DEPLOYMENT}))
    with pytest.raises(authority_switch.Refused, match="Postgres already took the authority"):
        await authority_switch.abort(object())
    assert frozen == ["pass lock", "quorum loom.storage_authority"]


async def test_an_abort_refuses_a_postgres_holding_no_switch_of_the_deployment(
    monkeypatch: pytest.MonkeyPatch, frozen: list[str]
) -> None:
    """Fails when an `--abort` thaws ClickHouse with no Postgres record to move: a step 5
    on the Postgres the switch copies into would not see it."""
    _session(monkeypatch, _Conn({"authority": "migrating", "epoch": 3, "deployment_id": "d-2"}))
    with pytest.raises(authority_switch.Refused, match="holds no switch of deployment d-1"):
        await authority_switch.abort(object())
    assert frozen == ["pass lock", "quorum loom.storage_authority"]


async def test_an_abort_refuses_while_a_switch_holds_the_pass_lock(
    monkeypatch: pytest.MonkeyPatch, frozen: list[str]
) -> None:
    """Fails when an `--abort` writes anything while a switch's passes hold the lock."""

    @contextlib.asynccontextmanager
    async def held() -> AsyncIterator[None]:
        raise authority_mover.Refused(authority_mover._PASS_HELD)
        yield

    monkeypatch.setattr(authority_mover, "pass_lock", held)
    with pytest.raises(authority_mover.Refused, match="holds this Postgres"):
        await authority_switch.abort(object())
    assert frozen == []


def _applied(
    monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]], postgres: list[Any]
) -> list[Any]:
    """A stopped deployment whose checks pass, whose ClickHouse answers `records` in turn
    and whose Postgres records `postgres` in turn (the last answer repeats); returns what
    the switch does, in order."""
    events: list[Any] = []
    copy = SimpleNamespace(copy_id="c1")
    markers = iter([None, copy])

    async def ch_record(_ch: Any, *, warn: bool = True) -> dict[str, Any]:
        return records.pop(0) if len(records) > 1 else records[0]

    async def pg_record() -> Any:
        return postgres.pop(0) if len(postgres) > 1 else postgres[0]

    async def passes(*_: Any, **__: Any) -> None:
        return None

    async def quorum(_ch: Any, table: str) -> None:
        events.append(f"quorum {table}")

    @contextlib.asynccontextmanager
    async def lock() -> AsyncIterator[None]:
        events.append("pass lock")
        try:
            yield
        finally:
            events.append("pass lock freed")

    async def one_marker(_ch: Any) -> Any:
        return next(markers)

    async def bind(record: dict[str, Any], marked: Any) -> Any:
        events.append(("bind", record["epoch"]))
        return copy

    async def mark(_ch: Any, c: Any) -> None:
        events.append("mark")

    async def ch_write(
        _ch: Any, authority: str, epoch: int, deployment_id: str, *, quorum: bool = False
    ) -> None:
        assert quorum
        events.append((authority, epoch))

    async def precopy(_ch: Any, c: Any, threads: int) -> Any:
        events.append("pass")
        return SimpleNamespace(
            scopes=1, orgs=1, rows=2, seconds=0.1, deferred=0, not_copied=lambda: "none left"
        )

    async def step_5(_ch: Any, deployment: str, epoch: int, bound: int) -> dict[str, int]:
        events.append(("step 5", epoch, bound))
        return {}

    monkeypatch.setattr(authority_mover, "check_settings", lambda: None)
    monkeypatch.setattr(pg_profile, "ch_record_if_migrated", ch_record)
    monkeypatch.setattr(pg_profile, "write_ch_record", ch_write)
    monkeypatch.setattr(authority_switch, "_pg_record", pg_record)
    for name in ("check_stopped", "check_erasures_ended", "wait_for_mutations"):
        monkeypatch.setattr(authority_switch, name, passes)
    monkeypatch.setattr(authority_switch, "check_directory_settled", passes)
    for name in ("check_ingestions_drained", "check_no_ttl"):
        monkeypatch.setattr(authority_mover, name, passes)
    monkeypatch.setattr(authority_mover, "check_quorum", quorum)
    monkeypatch.setattr(authority_mover, "pass_lock", lock)
    monkeypatch.setattr(authority_mover, "one_marker", one_marker)
    monkeypatch.setattr(authority_mover, "bind_postgres", bind)
    monkeypatch.setattr(authority_mover, "mark", mark)
    monkeypatch.setattr(authority_mover, "precopy", precopy)
    monkeypatch.setattr(authority_switch, "_switch_postgres", step_5)
    return events


async def test_a_switch_hands_step_5_the_epoch_postgres_records_after_its_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when step 5 checks an epoch other than the one Postgres records after this
    run's bind (read before it, Postgres records none), or when the switch writes a record
    before it checked the quorum of the record and of the marker."""
    record = {"authority": "clickhouse", "epoch": 1, "deployment_id": DEPLOYMENT}
    after_bind = {"authority": "migrating", "epoch": 7, "deployment_id": DEPLOYMENT}
    events = _applied(monkeypatch, [dict(record)], [None, after_bind])
    assert await authority_switch.switch(object(), 4, apply=True, forget_deleted=False) == 0
    assert events == [
        "quorum loom.storage_authority",
        "pass lock",
        "quorum loom.authority_copy",
        ("bind", 1),
        "mark",
        ("migrating", 2),
        "pass",
        "pass lock freed",
        ("step 5", 3, 7),
        ("postgres", 3),
    ]


async def test_a_switch_refuses_a_record_an_abort_moved_before_its_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a switch run again over its frozen record binds and copies after an
    `--abort` that ran between its checks and its lock thawed ClickHouse: it would copy
    while the deployment serves on ClickHouse, and flip at the thaw's epoch."""
    frozen = {"authority": "migrating", "epoch": 4, "deployment_id": DEPLOYMENT}
    thawed = {"authority": "clickhouse", "epoch": 5, "deployment_id": DEPLOYMENT}
    held = {"authority": "migrating", "epoch": 3, "deployment_id": DEPLOYMENT}
    events = _applied(monkeypatch, [frozen, thawed], [held])
    with pytest.raises(authority_switch.Refused, match="record changed since this switch read"):
        await authority_switch.switch(object(), 4, apply=True, forget_deleted=False)
    assert events == ["quorum loom.storage_authority", "pass lock", "pass lock freed"]


# A Postgres column of a stored answer the switch leaves to its default: a claim's lease
# and a committed answer's revisions, which a done answer has none of.
_PG_ONLY = {"lease_token", "lease_until", "revisions"}


def _ch_idempotency_columns() -> set[str]:
    from server.core.paths import SCHEMA_SQL

    body = re.search(
        r"CREATE TABLE IF NOT EXISTS loom\.idempotency\n\((.*?)\n\)", SCHEMA_SQL.read_text(), re.S
    )
    assert body is not None
    return set(re.findall(r"^\s*`(\w+)`", body.group(1), re.M))


def _pg_idempotency_columns() -> set[str]:
    from tests.unit._pg_tables import migrated_sql

    sql = migrated_sql()
    body = re.search(r"CREATE TABLE IF NOT EXISTS loom\.idempotency \((.*?)\n\);", sql, re.S)
    assert body is not None
    created = set(re.findall(r"^\s*(\w+) (?!KEY)", body.group(1), re.M)) - {"PRIMARY"}
    added = re.findall(r"ALTER TABLE loom\.idempotency ADD COLUMN IF NOT EXISTS (\w+)", sql)
    return created | set(added)


def test_the_idempotency_copy_reads_every_column_clickhouse_stores() -> None:
    select = authority_switch._IDEMPOTENCY.split(" FROM ")[0].removeprefix("SELECT ")
    read = {c.strip().rsplit(" AS ", 1)[-1] for c in select.split(", ")}
    assert read == _ch_idempotency_columns()


def test_the_idempotency_copy_writes_every_postgres_column_but_a_claim_s() -> None:
    insert = authority_switch._IDEMPOTENCY_INSERT
    named = insert[insert.index("(") + 1 : insert.index(")")]
    written = {c.strip() for c in named.split(",")}
    assert written | _PG_ONLY == _pg_idempotency_columns()
    assert not written & _PG_ONLY


class _Answers:
    """A ClickHouse client holding `rows` of `loom.idempotency`, read in one page."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows, self.rows = self.rows, []
        return rows


class _Sent:
    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append((sql, args))
        return "INSERT 0 0"


def _answer(
    key: str,
    checks: dict[Any, Any],
    served: list[Any] | None = None,
    items: list[tuple[Any, Any]] | None = None,
    touched: bool = False,
) -> dict[str, Any]:
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    return {
        "idempotency_key": key,
        "org": "acme",
        "subject": "human:ana",
        "body_hash": f"digest-{key}",
        "operation": "memory.set",
        "status_code": 200,
        "response_body": '{"id": "m-1"}',
        "response_headers": "{}",
        "created_at": now,
        "expires_at": now + timedelta(hours=1),
        "row_namespace": "team",
        "handler_checks": checks,
        "served_namespaces": served or [],
        "served_items": items or [],
        "touched_labelled": int(touched),
    }


async def test_the_idempotency_copy_carries_the_roles_a_replay_checks() -> None:
    """A replay is served only while the caller holds each role its handler was admitted
    at (`gates._handler_checks_held`): an answer copied without them would replay to a
    caller who lost one."""
    ch = _Answers(
        [
            _answer("k-checked", {b"ops": b"reader", "notes": "writer"}),
            _answer("k-none", {}),
            _answer("k-nul", {"bad\x00ns": "reader"}),
        ]
    )
    conn = _Sent()
    assert await authority_switch._copy_idempotency(ch, conn) == 2
    [(sql, args)] = conn.sent
    assert sql == authority_switch._IDEMPOTENCY_INSERT
    assert len(args) == 15
    assert args[1] == ["k-checked", "k-none"]
    assert [json.loads(a) if a else a for a in args[11]] == [
        {"ops": "reader", "notes": "writer"},
        None,
    ]


async def test_the_idempotency_copy_carries_the_namespaces_a_replay_served_from() -> None:
    """A replay records them under the resend's run (`run_reads.served_names`), null for
    none as `_pg_store` writes; one Postgres cannot store leaves the answer out, as a check
    of that kind does."""
    ch = _Answers(
        [
            _answer("k-served", {}, [b"ops", "team"]),
            _answer("k-none", {}),
            _answer("k-nul-served", {}, ["bad\x00ns"]),
        ]
    )
    conn = _Sent()
    assert await authority_switch._copy_idempotency(ch, conn) == 2
    [(_, args)] = conn.sent
    assert args[1] == ["k-served", "k-none"]
    assert [json.loads(a) if a else a for a in args[12]] == [["ops", "team"], None]


async def test_the_idempotency_copy_carries_the_documents_a_replay_served() -> None:
    """A replay records each mirrored document the first call served
    (`run_reads.record_replay`), as `_pg_store` keeps them: pairs of mirror and source URI,
    null for none. One Postgres cannot store leaves the answer out."""
    ch = _Answers(
        [
            _answer("k-items", {}, ["team"], [(b"docs", b"s3://a"), ("docs", "s3://b")]),
            _answer("k-none", {}),
            _answer("k-nul-item", {}, [], [("docs", "s3://bad\x00")]),
        ]
    )
    conn = _Sent()
    assert await authority_switch._copy_idempotency(ch, conn) == 2
    [(_, args)] = conn.sent
    assert args[1] == ["k-items", "k-none"]
    assert [json.loads(a) if a else a for a in args[13]] == [
        [["docs", "s3://a"], ["docs", "s3://b"]],
        None,
    ]


async def test_the_idempotency_copy_carries_whether_a_replay_touched_a_labelled_row() -> None:
    """A resend reads from the stored answer whether its call touched a labelled row
    (`idempotency._done_hit`), and its ledger row keeps no payload when it did: an answer
    copied without the flag would replay after the switch with the labelled call's key and
    argument digest in its row. True for a labelled answer, null for none, as `_pg_store`
    writes it."""
    ch = _Answers([_answer("k-labelled", {}, touched=True), _answer("k-plain", {})])
    conn = _Sent()
    assert await authority_switch._copy_idempotency(ch, conn) == 2
    [(_, args)] = conn.sent
    assert args[1] == ["k-labelled", "k-plain"]
    assert args[14] == [True, None]


@pytest.mark.parametrize(
    "body",
    [
        '{"note": "a\\u0000b"}',
        '{"note": "\\ud800"}',
        '{"\\udc00": 1}',
        '{"score": NaN}',
        '{"score": -Infinity}',
    ],
    ids=["nul", "lone-surrogate", "lone-surrogate-key", "nan", "infinity"],
)
async def test_an_answer_whose_body_jsonb_refuses_is_left_out(body: str) -> None:
    """`json.loads` reads a NUL or lone surrogate escape and `NaN`, which the ClickHouse
    store's `json.dumps` writes for a float that is not a number; Postgres's jsonb refuses
    each, and one such answer in the insert would fail step 5's whole transaction."""
    ch = _Answers(
        [
            {**_answer("k-refused", {}), "response_body": body},
            {**_answer("k-bodiless", {}), "response_body": "null"},
            _answer("k-kept", {}),
        ]
    )
    conn = _Sent()
    assert await authority_switch._copy_idempotency(ch, conn) == 2
    [(_, args)] = conn.sent
    assert args[1] == ["k-bodiless", "k-kept"]
    assert args[6] == ["null", '{"id": "m-1"}']


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_switch_waits_for_each_org_its_directory_holds_that_is_not_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing reads the deployment's own org directory under the Postgres authority, so
    the switch refuses while an org there is suspended (by a platform admin, or by an
    absorb that gave it to another deployment) or being deleted, and while one is deleted
    until the operator says its tokens are revoked (`--forget-deleted-orgs`), on the
    table's own definition: a later version of an org's row is the row. An active org
    passes. A router's cell keeps its directory in the router's Postgres."""

    def directory(*rows: str) -> LocalCH:
        insert = "INSERT INTO loom.org_directory (org, version, state) VALUES " + ", ".join(rows)
        return LocalCH(ddl("org_directory"), insert)

    unsettled = directory(
        "('acme', 1, 'active')",
        "('initech', 1, 'active')",
        "('initech', 2, 'suspended')",
        "('hooli', 1, 'deleting')",
        "('gone', 1, 'deleted')",
        "('back', 1, 'suspended')",
        "('back', 2, 'active')",
    )
    with pytest.raises(authority_switch.Refused) as refused:
        await authority_switch.check_directory_settled(unsettled, forget_deleted=True)
    said = str(refused.value)
    assert said.startswith(
        "this deployment's org directory holds hooli (deleting), initech (suspended), which "
        "the Postgres authority does not read"
    )
    # Its ops run with auth on, and an org an absorb gave away is served elsewhere.
    assert "With auth on, delete each suspended org with org.delete" in said
    assert "with org.update only when no other deployment serves it" in said
    assert said.endswith("then switch")
    # A deleted org is settled for good, but its unexpired tokens would serve again:
    # refused until the operator says they are revoked.
    deleted = directory("('acme', 1, 'active')", "('gone', 1, 'deleted')")
    with pytest.raises(authority_switch.Refused) as refused:
        await authority_switch.check_directory_settled(deleted, forget_deleted=False)
    assert str(refused.value).startswith(
        "this deployment's org directory holds gone (deleted), whose refusal the Postgres "
        "authority does not keep"
    )
    assert str(refused.value).endswith("then switch with --forget-deleted-orgs")
    await authority_switch.check_directory_settled(deleted, forget_deleted=True)
    monkeypatch.setattr(settings, "cell", "cell-1")
    await authority_switch.check_directory_settled(object(), forget_deleted=False)


def test_the_command_hands_the_switch_its_flag_and_refuses_it_with_abort(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom authority switch --forget-deleted-orgs` does not reach the switch,
    or when `--abort`, which undoes a switch, takes the flag."""
    import argparse

    seen: list[bool] = []

    async def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    async def switch(_ch: Any, _threads: int, *, apply: bool, forget_deleted: bool) -> int:
        seen.append(forget_deleted)
        return 0

    async def abort(_ch: Any) -> int:
        pytest.fail("the abort ran")

    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    monkeypatch.setattr(authority_switch, "connect_declared", nothing)
    monkeypatch.setattr(authority_switch, "disconnect", nothing)
    monkeypatch.setattr(authority_switch, "switch", switch)
    monkeypatch.setattr(authority_switch, "abort", abort)

    def run(*, abort: bool, forget: bool) -> int:
        args = argparse.Namespace(threads=4, apply=False, abort=abort, forget_deleted_orgs=forget)
        return authority_switch._cmd_switch(args)

    assert run(abort=False, forget=True) == run(abort=False, forget=False) == 0
    assert seen == [True, False]
    assert run(abort=True, forget=True) == 1
    assert "--forget-deleted-orgs goes with a switch, not with --abort" in capsys.readouterr().err


def test_a_refusal_names_ten_orgs_and_counts_the_rest() -> None:
    rows = [(f"org-{i:02}", "suspended") for i in range(12)]
    said = str(authority_switch.unsettled_refusal(rows, "switch", forget_deleted=False))
    assert "org-09 (suspended) and 2 more (org.list with a state), which" in said
    assert "org-10" not in said
    assert authority_switch.unsettled_refusal([], "switch", forget_deleted=False) is None


async def test_the_switch_reads_the_directory_before_it_freezes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`switch` runs the directory's check with the others, before it binds, freezes or
    copies: a dry run over an unsettled directory is refused."""

    async def ch_record(_ch: Any, *, warn: bool = True) -> dict[str, Any]:
        return {"authority": "clickhouse", "epoch": 1, "deployment_id": DEPLOYMENT}

    async def pg_record() -> None:
        return None

    async def passes(_ch: Any) -> None:
        return None

    class Directory:
        async def query_all(self, sql: str, **_: Any) -> list[dict[str, Any]]:
            assert "loom.org_directory FINAL" in sql
            return [{"org": "initech", "state": "suspended"}]

    monkeypatch.setattr(authority_mover, "check_settings", lambda: None)
    monkeypatch.setattr(pg_profile, "ch_record_if_migrated", ch_record)
    monkeypatch.setattr(authority_switch, "_pg_record", pg_record)
    monkeypatch.setattr(authority_switch, "check_stopped", passes)
    monkeypatch.setattr(authority_switch, "check_erasures_ended", passes)
    with pytest.raises(authority_switch.Refused, match=r"holds initech \(suspended\)"):
        await authority_switch.switch(Directory(), 4, apply=False, forget_deleted=True)
