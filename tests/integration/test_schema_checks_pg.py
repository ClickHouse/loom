"""Schema checks under the Postgres authority, against Postgres on a database of the test's
own (LOOM_PG_DSN) and the ClickHouse the run names: concurrent sets at one below the ceiling
attach exactly one target; a set beside a namespace erasure answers 503 and then reads it,
writing nothing, and a set the erasure waits on is deleted by it; while a user erasure is
open a set reads the directory between two turns, holding no lock an eraser waits for, and
the caller's own erasure or an unreadable directory refuses it; the user step rewrites only
the user's definitions, which the residue counts by actor; a detach deletes the row; and the
first boot's step copies each attached target's newest ClickHouse definition, resuming after
a stop, also from a page that ends on a key Postgres cannot store, leaving a definition
Postgres cannot store and every ClickHouse row in place, so the definitions and the list
read from Postgres answer what the ClickHouse authority's reads answer
(server/knowledge/store/pg_schema_checks.py, server/knowledge/app/schema_checks_boot.py)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from server.core import mode_steps, pg, pg_code_repos
from server.core.datetimes import to_naive_utc
from server.core.errors import OverloadedError, ValidationError
from server.erasure.domain.scopes import ERASED, Unfinished
from server.erasure.store import steps_pg
from server.knowledge.api.models_schema_checks import SchemaCheckSetInput
from server.knowledge.app import schema_checks as app
from server.knowledge.app import schema_checks_boot
from server.knowledge.domain import schema_checks as rules
from server.knowledge.store import schema_checks as store
from server.memory.domain.stewardship import Head
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio

NS, SHA = "team", "a" * 64
STEP = "heads_copied:knowledge_schema_checks"
OBJECTS = [{"database": "sales", "table": "orders", "column": "id"}]


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        # The repository registry's head was copied, as a boot leaves it: the in-use
        # check reads it.
        monkeypatch.setattr(mode_steps, "_passed", {pg_code_repos.STEP})
        try:
            yield target
        finally:
            await pg.close_pool()


@pytest.fixture
def world(dsn: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A set's reads outside Postgres: a registration, a memory head, a fleet that holds
    the table and no result, so a call's statements are Postgres's alone."""

    async def find(*_: Any) -> dict[str, Any]:
        return {"databases": ["sales"], "tombstoned_at": None}

    async def heads(org: str, ns: str, targets: list[Any]) -> dict[Any, Head]:
        return {t: Head(content_sha256=SHA, version=7) for t in targets}

    async def results(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    async def fleet_at(*_: Any) -> bool:
        return True

    monkeypatch.setattr(app.registrations, "find", find)
    monkeypatch.setattr(app, "stewardship_heads", heads)
    monkeypatch.setattr(app.store, "results", results)
    monkeypatch.setattr(app, "get_client", lambda: object())
    monkeypatch.setattr("server.auth.machines.fleet_at", fleet_at)
    return {"org": unique_org("schema-checks-pg")}


async def _set(org: str, key: str) -> Any:
    admin = principal("admin", org=org, subject="bo", service_account=False, namespaces=(NS,))
    body = {
        "target_kind": "memory",
        "target_key": key,
        "if_match_sha256": SHA,
        "source": "warehouse",
        "objects": OBJECTS,
    }
    with acting_as(admin):
        return await app.handle_schema_checks_set(
            SchemaCheckSetInput(org=org, namespace=NS, **body)
        )


async def _detach(org: str, key: str) -> Any:
    admin = principal("admin", org=org, subject="bo", service_account=False, namespaces=(NS,))
    body = {"target_kind": "memory", "target_key": key, "objects": []}
    with acting_as(admin):
        return await app.handle_schema_checks_set(
            SchemaCheckSetInput(org=org, namespace=NS, **body)
        )


async def _seed(org: str, count: int, *, actor: str = "human:ana") -> None:
    """`count` attached checks of the namespace, keys k0, k1, ..."""
    await pg.execute(
        "INSERT INTO loom.knowledge_schema_checks (org, namespace, target_kind, target_key, "
        "definition_id, at, actor, source_class) "
        "SELECT $1, $2, 'memory', 'k' || i, gen_random_uuid(), now(), $4, 'asserted' "
        "FROM generate_series(0, $3 - 1) AS i",
        org,
        NS,
        count,
        actor,
    )


async def _definitions(org: str) -> list[Any]:
    return await pg.fetch(
        "SELECT target_key, source_name, actor FROM loom.knowledge_schema_checks WHERE org = $1 "
        "ORDER BY target_key",
        org,
    )


async def _settled(org: str, key: str) -> Any:
    """The set's answer once the namespace's lock lets it through: a 503 is sent again."""
    for _ in range(100):
        try:
            return await _set(org, key)
        except OverloadedError:
            await asyncio.sleep(0.05)
    return await _set(org, key)


async def test_concurrent_sets_one_below_the_ceiling_attach_exactly_one(
    world: dict[str, Any], ch: Any
) -> None:
    org = world["org"]
    await _seed(org, rules.MAX_CHECKS - 1)

    out = await asyncio.gather(
        *(_settled(org, f"new-{i}") for i in range(6)), return_exceptions=True
    )

    assert sum(1 for o in out if not isinstance(o, BaseException) and o.changed) == 1
    refused = [o for o in out if isinstance(o, BaseException)]
    assert len(refused) == 5 and all(isinstance(o, ValidationError) for o in refused)
    assert all(f"has {rules.MAX_CHECKS} schema checks" in str(o) for o in refused)
    assert len(await _definitions(org)) == rules.MAX_CHECKS
    assert len(await store.attached(org, NS, rules.MAX_CHECKS + 1, ch=ch)) == rules.MAX_CHECKS


async def test_a_detach_deletes_the_definition(world: dict[str, Any]) -> None:
    org = world["org"]
    assert (await _set(org, "k")).changed
    assert [r["target_key"] for r in await _definitions(org)] == ["k"]

    assert (await _detach(org, "k")).changed
    assert await _definitions(org) == []
    assert not (await _detach(org, "k")).changed


async def _waiting_on_advisory_lock() -> None:
    """Return once a session waits for an advisory lock."""
    for _ in range(200):
        waiting = await pg.fetchval(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
        )
        if waiting:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("no session waits for an advisory lock")


async def test_a_set_beside_a_namespace_erasure_answers_503_then_reads_the_erasure(
    world: dict[str, Any], dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the erasure holds the org's schema-check lock a set answers 503 and writes
    nothing; once it committed, a set takes the lock and reads the erasure, registered
    before its step ran, and refuses."""
    org = world["org"]
    registered = False

    async def erasure_since(*_: Any, **__: Any) -> bool:
        return registered

    monkeypatch.setattr(app, "erasure_since", erasure_since)
    eraser = await asyncpg.connect(dsn)
    try:
        tx = eraser.transaction()
        await tx.start()
        await pg.fence_schema_checks(eraser, org)
        with pytest.raises(OverloadedError, match="being changed"):
            await _set(org, "k")
        registered = True
        await eraser.execute("DELETE FROM loom.knowledge_schema_checks WHERE org = $1", org)
        await tx.commit()
    finally:
        await eraser.close()

    with pytest.raises(ValidationError, match="an erasure reached"):
        await _set(org, "k")
    assert await _definitions(org) == []


async def test_a_set_the_namespace_erasure_waits_on_is_deleted_by_it(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    org = world["org"]
    inside, release = asyncio.Event(), asyncio.Event()

    async def erasure_since(*_: Any, **__: Any) -> bool:
        inside.set()
        await release.wait()
        return False

    monkeypatch.setattr(app, "erasure_since", erasure_since)
    setting = asyncio.create_task(_set(org, "k"))
    await inside.wait()
    erasing = asyncio.create_task(steps_pg.delete_pg_schema_checks_by_namespace(org, NS))
    await _waiting_on_advisory_lock()
    release.set()

    assert (await setting).changed
    assert await erasing == 1
    assert await _definitions(org) == []
    assert not await steps_pg.pg_holds_namespace(org, NS)
    assert (await steps_pg.pg_residue(org, "namespace", NS))["pg:loom.knowledge_schema_checks"] == 0


async def _open_user_erasure(org: str, user: str) -> None:
    await pg.execute(
        "INSERT INTO loom.erasure_ledger (org, id, scope_type, scope_value, requested_at, "
        "requester) VALUES ($1, $2, 'user_id', $3, now(), 'ops')",
        org,
        uuid.uuid4(),
        user,
    )


class _Watched:
    """The set's turns and every ClickHouse statement, in the order they ran: `locked` once
    the turn holds its locks, then `committed` or `rolled back`. A ClickHouse read waits
    for `release` once `held` is set."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.events: list[str] = []
        self.down = False
        self.held = False
        self.reading, self.release = asyncio.Event(), asyncio.Event()
        turn = app.pg_schema_checks.turn

        @contextlib.asynccontextmanager
        async def watched(org: str, ns: str) -> AsyncIterator[Any]:
            try:
                async with turn(org, ns) as conn:
                    self.events.append("locked")
                    yield conn
            except BaseException:
                self.events.append("rolled back")
                raise
            self.events.append("committed")

        monkeypatch.setattr(app.pg_schema_checks, "turn", watched)
        monkeypatch.setattr("server.core.ch.get_client", lambda: self)

    async def query_all(self, sql: str, **_: Any) -> list[dict[str, Any]]:
        self.events.append("clickhouse")
        if self.held:
            self.reading.set()
            await self.release.wait()
        if self.down:
            raise ConnectionError("ClickHouse did not answer")
        return []


async def test_another_person_s_erasure_reads_the_directory_with_no_lock_held(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first turn ends with nothing written, the caller's spellings are read with no
    turn open, and the second turn writes the definition."""
    org = world["org"]
    await _open_user_erasure(org, "ana")
    watched = _Watched(monkeypatch)

    assert (await _set(org, "k")).changed

    assert watched.events == ["locked", "rolled back", "clickhouse", "locked", "committed"]
    assert [r["target_key"] for r in await _definitions(org)] == ["k"]


async def test_an_eraser_takes_the_lock_while_a_set_reads_the_directory(
    world: dict[str, Any], dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An eraser waits only for a set's Postgres statements, never for its ClickHouse
    read."""
    org = world["org"]
    await _open_user_erasure(org, "ana")
    watched = _Watched(monkeypatch)
    watched.held = True
    setting = asyncio.create_task(_set(org, "k"))
    await asyncio.wait_for(watched.reading.wait(), 10)

    eraser = await asyncpg.connect(dsn)
    try:
        async with eraser.transaction():
            await eraser.execute("SET LOCAL lock_timeout = '2s'")
            await pg.fence_schema_checks(eraser, org)
    finally:
        await eraser.close()
        watched.release.set()

    assert (await setting).changed
    assert [r["target_key"] for r in await _definitions(org)] == ["k"]


async def test_the_caller_s_own_erasure_or_an_unreadable_directory_refuses_the_set(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    org = world["org"]
    await _open_user_erasure(org, "ana")
    watched = _Watched(monkeypatch)
    watched.down = True
    with pytest.raises(ValidationError, match="an erasure reached"):
        await _set(org, "k")
    assert watched.events == ["locked", "rolled back", "clickhouse"]

    watched.down = False
    await _open_user_erasure(org, "BO")
    with pytest.raises(ValidationError, match="an erasure reached"):
        await _set(org, "k")
    assert await _definitions(org) == []


async def test_a_set_with_no_user_erasure_open_reads_no_directory(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    org = world["org"]
    watched = _Watched(monkeypatch)
    assert (await _set(org, "k")).changed
    assert watched.events == ["locked", "committed"]


async def test_the_user_step_rewrites_only_the_user_s_definitions_and_the_residue_counts_them(
    world: dict[str, Any],
) -> None:
    org = world["org"]
    await _seed(org, 2, actor="human:bo")
    await pg.execute(
        "UPDATE loom.knowledge_schema_checks SET actor = 'process:bo' "
        "WHERE org = $1 AND target_key = 'k1'",
        org,
    )
    await pg.execute(
        "INSERT INTO loom.knowledge_schema_checks (org, namespace, target_kind, target_key, "
        "definition_id, at, actor, source_class) VALUES ($1, $2, 'memory', 'other', "
        "gen_random_uuid(), now(), 'human:ana', 'asserted')",
        org,
        NS,
    )
    before = datetime.now(UTC) - timedelta(minutes=1)
    user = await steps_pg.pg_residue(org, "user_id", "bo", spellings=["bo"])
    assert user["pg:loom.knowledge_schema_checks"] == 2
    namespace = await steps_pg.pg_residue(org, "namespace", NS)
    assert namespace["pg:loom.knowledge_schema_checks"] == 3
    assert await steps_pg.pg_holds_namespace(org, NS)
    steps = {"pg_schema_checks.erase"}
    assert (
        await steps_pg.pg_written_after(org, "user_id", "bo", before, steps, spellings=["bo"]) == 2
    )

    assert await steps_pg.scrub_pg_schema_checks_by_user(org, ["bo"]) == 2

    assert [(r["target_key"], r["actor"]) for r in await _definitions(org)] == [
        ("k0", ERASED),
        ("k1", ERASED),
        ("other", "human:ana"),
    ]
    user = await steps_pg.pg_residue(org, "user_id", "bo", spellings=["bo"])
    assert user["pg:loom.knowledge_schema_checks"] == 0
    assert (
        await steps_pg.pg_written_after(org, "user_id", "bo", before, steps, spellings=["bo"]) == 0
    )


@pytest.fixture
async def ch(dsn: str) -> AsyncIterator[Any]:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


_CH_COLUMNS = [
    "org",
    "namespace",
    "agent",
    "target_kind",
    "target_key",
    "at",
    "event",
    "event_id",
    "definition_id",
    "target_sha256",
    "target_version",
    "source_name",
    "objects",
    "outcome",
    "reason",
    "evidence",
    "actor",
    "source_class",
]


def _ch_row(org: str, key: str, second: int, event: str, **fields: Any) -> list[Any]:
    event_id = fields.pop("event_id", str(uuid.uuid4()))
    row = {
        "org": org,
        "namespace": NS,
        "agent": "-",
        "target_kind": "memory",
        "target_key": key,
        "at": datetime(2026, 1, 1) + timedelta(seconds=second),
        "event": event,
        "event_id": event_id,
        "definition_id": event_id,
        "target_sha256": SHA,
        "target_version": 3,
        "source_name": "warehouse",
        "objects": '[{"database":"sales","table":"orders","column":"id","type":""}]',
        "outcome": "passed" if event == "result" else "",
        "reason": "",
        "evidence": "[]",
        "actor": "human:bo",
        "source_class": "asserted",
        **fields,
    }
    return [row[c] for c in _CH_COLUMNS]


async def test_the_first_boot_copies_each_target_s_newest_definition_and_leaves_clickhouse(
    world: dict[str, Any], ch: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targets with results between their definitions, a detach, a tie in `at` and a
    newest definition holding a NUL, in pages of two, the walk stopped after its first
    page and resumed. The step ignores the unfinished erasure of the org: the resumed saga
    erases in Postgres what it copies."""
    org = world["org"]
    tie = sorted(str(uuid.uuid4()) for _ in range(2))
    rows = [
        _ch_row(org, "a", 0, "define"),
        _ch_row(org, "a", 1, "result"),
        _ch_row(org, "a", 2, "remove"),
        _ch_row(org, "a", 3, "define", event_id=tie[0]),
        _ch_row(org, "a", 3, "define", event_id=tie[1], source_name="lake"),
        _ch_row(org, "a", 4, "result", outcome="drift"),
        _ch_row(org, "b", 0, "define"),
        _ch_row(org, "c", 0, "define"),
        _ch_row(org, "c", 1, "remove"),
        _ch_row(org, "d", 0, "define"),
        _ch_row(org, "d", 1, "define", objects='[{"type":"\x00"}]'),
    ]
    ch_client.insert("loom.knowledge_schema_checks", rows, column_names=_CH_COLUMNS)
    monkeypatch.setattr(schema_checks_boot, "_PAGE", 2)
    reads = 0
    walk = store.definition_events

    async def stopped_after_one_page(*a: Any, **k: Any) -> list[dict[str, Any]]:
        nonlocal reads
        reads += 1
        if reads == 2:
            raise ConnectionError("stopped")
        return await walk(*a, **k)

    monkeypatch.setattr(store, "definition_events", stopped_after_one_page)
    step = schema_checks_boot.mode_step(ch, Unfinished(orgs=frozenset({org})))
    with pytest.raises(ConnectionError):
        await mode_steps.run_once(STEP, step)
    assert await mode_steps.open_steps([STEP]) == [STEP]
    await mode_steps.run_once(STEP, schema_checks_boot.mode_step(ch, Unfinished()))
    assert await mode_steps.open_steps([STEP]) == []

    # `c` was detached, so no row holds it; `d`'s newest definition holds a NUL.
    assert [r["target_key"] for r in await _definitions(org)] == ["a", "b"]
    # Every ClickHouse row stays, frozen.
    left = ch_client.query(
        "SELECT count() FROM loom.knowledge_schema_checks WHERE org = {o:String}",
        parameters={"o": org},
    ).first_row[0]
    assert left == len(rows)
    for key in ("a", "b", "c", "d"):
        from_pg = await store.newest_definition_event(org, NS, "memory", key, "-")
        with monkeypatch.context() as patch:
            patch.setattr(pg, "enabled", lambda: False)
            from_ch = await store.newest_definition_event(org, NS, "memory", key, "-", ch=ch)
        assert from_ch is not None
        if key in ("c", "d"):
            assert from_pg is None, key  # detached, or its newest holds a NUL: no row
            continue
        assert from_pg is not None and _plain(from_pg) == _plain(from_ch), key
    from_pg_list = await store.attached(org, NS, 501, ch=ch)
    with monkeypatch.context() as patch:
        patch.setattr(pg, "enabled", lambda: False)
        from_ch_list = await store.attached(org, NS, 501, ch=ch)
    # `d`'s definition is the one Postgres cannot store: ClickHouse lists it alone.
    assert [_plain(r) for r in from_pg_list] == [
        _plain(r) for r in from_ch_list if r["target_key"] != "d"
    ]
    assert [r["target_key"] for r in from_pg_list] == ["a", "b"]


def _plain(value: Any) -> Any:
    """`value` with ids as text and times naive UTC, so the two stores' answers compare."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, datetime):
        return to_naive_utc(value)
    if type(value).__name__ == "UUID":
        return str(value)
    return value


async def test_the_copy_resumes_from_a_page_that_ends_on_a_key_postgres_cannot_store(
    world: dict[str, Any], ch: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first page's last row holds a NUL in its key, so the cursor the step records
    does. The walk stops after that page, and the next boot reads the cursor back from
    Postgres and copies the rest from it."""
    org = world["org"]
    rows = [_ch_row(org, key, 0, "define") for key in ("a", "b\x00", "c", "d")]
    ch_client.insert("loom.knowledge_schema_checks", rows, column_names=_CH_COLUMNS)
    monkeypatch.setattr(schema_checks_boot, "_PAGE", 2)
    afters: list[Any] = []
    walk = store.definition_events
    # The walk reads the whole table, where another test's org can sort before this one:
    # the first read starts at this org, so the first page holds `a` and `b\x00`.
    first = json.dumps([org, "", "", "", "", "1970-01-01T00:00:00.000", str(uuid.UUID(int=0))])

    async def stopped_after_one_page(after: Any, *a: Any, **k: Any) -> list[dict[str, Any]]:
        afters.append(after)
        if len(afters) == 2:
            raise ConnectionError("stopped")
        return await walk(after or first, *a, **k)

    monkeypatch.setattr(store, "definition_events", stopped_after_one_page)
    with pytest.raises(ConnectionError):
        await mode_steps.run_once(STEP, schema_checks_boot.mode_step(ch, Unfinished()))
    assert [r["target_key"] for r in await _definitions(org)] == ["a"]

    await mode_steps.run_once(STEP, schema_checks_boot.mode_step(ch, Unfinished()))

    assert await mode_steps.open_steps([STEP]) == []
    # The resumed boot's first read starts past the cursor it read from Postgres.
    assert json.loads(afters[2])[3] == "b\x00"
    assert [r["target_key"] for r in await _definitions(org)] == ["a", "c", "d"]
