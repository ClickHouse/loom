"""A run's record of the namespaces it read against a real ClickHouse
(`server.memory.store.run_reads`): a record reads back through its chain, a run of
another org is no run, rows past their expiry are not read, a read under each erasure
step's filter is pruned by its skip index, each step leaves none of its scope's rows,
and a read recorded after an erasure was asked for is not its residue. Over HTTP, in
`label_world`: a bot's read under its run goes under the run and its token, and so does
its read as a person, whose erasure leaves the bot's own; a header naming a run another
family or another org began adds nothing to it; and of the world's callers reading under
no run, only the bots that can write record, each under its token."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any

import pytest

from server.core import ch
from server.core.datetimes import naive_utc_now
from server.core.errors import NotFoundError
from server.erasure.store import census, steps_ledgers
from server.erasure.store.mutations import ns_list_predicate, recorded_scope
from server.erasure.store.predicates import NS_EQ, RUN_READ_READER, table_session_pred
from server.memory.app import run_reads
from server.memory.domain.labels import Claims, principal_of
from server.settings import settings
from tests.integration._resources import ch_client_from_env, unique_org
from tests.integration.label_world import World
from tests.integration.label_world import world as world

pytestmark = pytest.mark.asyncio


@pytest.fixture
def raw() -> Iterator[Any]:
    client = ch_client_from_env()
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    run_reads._families.clear()
    yield connected
    await connected.disconnect()


BOT = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))
PERSON = principal_of(Claims("p1@example.com", token_id="jti-p", person="p1@example.com"))
DELEGATED = principal_of(Claims("p1@example.com", token_id="jti-d", act="sa:x"))


def _read(
    org: str,
    key: str,
    ns: str,
    p: Any,
    *,
    user: str = "-",
    session: str = "-",
    own: str = "team",
) -> dict[str, Any]:
    """A read row of `ns` by a request that named `own` as its namespace."""
    ident = run_reads.Ident(user_id=user, session_id=session, namespace=own, actor=p.subject)
    return run_reads._row(org, key, "read", ns, 0, "", p, ident)


async def _count(raw: Any, org: str, where: str = "1") -> int:
    return int(
        raw.query(
            f"SELECT count() FROM loom.run_reads WHERE org = '{org}' AND {where}"
        ).result_rows[0][0]
    )


async def _seed(client: Any, rows: list[dict[str, Any]]) -> None:
    """Rows as they are, their `first_read_at` too, which a record stamps when sent."""
    await client.insert("loom.run_reads", rows)


async def test_a_record_reads_back_through_its_chain(client: Any) -> None:
    org = unique_org("runreads")
    await run_reads.begin(org, "x0", BOT)
    await run_reads.begin(org, "x1", BOT, parent="x0")
    await run_reads.store.insert(
        [_read(org, "run:x0", "r1", BOT), _read(org, "tok:jti-x::", "r1", BOT)]
    )
    got = await run_reads.reads_of(org, "run:x1")
    assert got.chain == ("run:x1", "run:x0") and got.entries == frozenset({"r1#0"})
    assert (await run_reads.reads_of(org, "tok:jti-x::")).audiences == frozenset({""})
    assert (await run_reads.family_of_run(unique_org("other"), "x0")) is None


async def test_a_row_past_its_expiry_is_not_read(client: Any) -> None:
    org = unique_org("runreads")
    row = _read(org, "run:old", "r1", BOT)
    row["first_read_at"] = naive_utc_now() - timedelta(days=2)
    row["expires_at"] = (naive_utc_now() - timedelta(days=1)).replace(microsecond=0)
    await _seed(client, [row])
    assert not (await run_reads.reads_of(org, "run:old")).recorded


async def _residue(org: str, scope_type: str, value: str, **kw: Any) -> int:
    # No user of these cases holds an entity record: a user scope binds no contact key.
    counts = await census.table_residue(org, scope_type, value, contact_keys=[], **kw)
    return counts["loom.run_reads"]


async def test_a_read_recorded_after_an_erasure_was_asked_for_is_not_its_residue(
    client: Any,
) -> None:
    """A reader who goes on reading in an erased namespace or session, or as an erased user,
    records reads behind the step: counted, they would fail the erasure for as long.
    One recorded in the erasure's own second is still its residue, and so is every item
    read of a namespace, which serves no document once erased."""
    org = unique_org("runreads")
    asked = naive_utc_now().replace(microsecond=500_000) - timedelta(minutes=1)
    session = json.dumps({"namespace": "team", "session_id": "s1"})
    row = _read(org, "run:a", "r1", PERSON, user="p1@example.com", session="s1")
    scopes: list[tuple[str, str, dict[str, Any]]] = [
        ("namespace", "r1", {}),
        ("session", session, {}),
        ("user_id", "p1@example.com", {"spellings": ["p1@example.com"]}),
    ]
    for recorded, left in ((asked + timedelta(seconds=1), 0), (asked, 1)):
        await _seed(client, [{**row, "first_read_at": recorded}])
        with recorded_scope(asked):
            for scope_type, value, kw in scopes:
                assert await _residue(org, scope_type, value, **kw) == left, scope_type
    late = {"first_read_at": asked + timedelta(seconds=1), "namespace": "r2", "session_id": "s2"}
    await _seed(client, [{**row, **late, "kind": "item", "item": "doc-1"}])
    with recorded_scope(asked):
        assert await _residue(org, "namespace", "r2") == 1
        value = json.dumps({"namespace": "team", "session_id": "s2"})
        assert await _residue(org, "session", value) == 0


async def test_a_latency_reading_after_an_erasure_was_asked_for_is_not_its_residue(
    client: Any,
) -> None:
    """A slow read of an erased namespace records a reading in `loom.events` under its name,
    behind the step; one recorded in the erasure's own second is still residue."""
    org = unique_org("runreads")
    asked = naive_utc_now().replace(microsecond=500_000) - timedelta(minutes=1)
    for ts, left in ((asked + timedelta(seconds=1), 0), (asked, 1)):
        row = {"kind": "budget_violation", "org": org, "namespace": "r1", "ts": ts}
        await client.insert("loom.events", [row])
        with recorded_scope(asked):
            counts = await census.residue_census(org, "namespace", "r1")
            assert counts["loom.events"] == left


async def test_each_erasure_step_leaves_none_of_its_scope(client: Any, raw: Any) -> None:
    org = unique_org("runreads")
    session = json.dumps({"namespace": "team", "session_id": "s1"})
    await run_reads.store.insert(
        [
            _read(org, "run:a", "r1", BOT),
            _read(org, "run:b", "r2", PERSON, user="p1@example.com", session="s1"),
            _read(org, "tok:jti-d:p1@example.com:", "r3", DELEGATED),
            _read(org, "tok:jti-x::", "r4", BOT),
            # Another namespace's session of the same id.
            _read(org, "run:c", "r5", BOT, session="s1", own="other"),
        ]
    )
    await steps_ledgers.delete_run_reads_by_namespace(org, "r1")
    assert await _count(raw, org, "namespace = 'r1'") == 0
    assert await _residue(org, "namespace", "r1") == 0
    await steps_ledgers.delete_run_reads_by_session(org, "team", "s1")
    assert await _count(raw, org, "session_id = 's1'") == 1
    assert await _residue(org, "session", session) == 0
    # The person's erasure reaches the reads made for them, and keeps the bot's own.
    await steps_ledgers.delete_run_reads_by_user(org, ["P1@example.com"])
    assert await _count(raw, org, "has(subjects, 'p1@example.com')") == 0
    assert await _residue(org, "user_id", "p1@example.com", spellings=["p1@example.com"]) == 0
    assert await _count(raw, org) == 2
    # The bot's own erasure, by its subject.
    await steps_ledgers.delete_run_reads_by_user(org, ["sa:x"])
    assert await _residue(org, "user_id", "sa:x", spellings=["sa:x"]) == 0
    assert await _count(raw, org) == 0


async def test_a_parent_past_its_retention_is_no_run(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.tasks.app import run as run_handlers
    from server.tasks.app.run_resolve import NO_RUN

    org = unique_org("runreads")
    monkeypatch.setattr(settings, "run_reads_retention_days", 1)
    rows = [
        run_reads._row(org, "run:old", "begin", "", 0, "", BOT, run_reads.Ident(actor="sa:x")),
        _read(org, "run:old", "r1", BOT),
    ]
    for row in rows:  # written two days back, so past the retention they were stamped with
        row["first_read_at"] = naive_utc_now() - timedelta(days=2)
        row["expires_at"] -= timedelta(days=2)
    await _seed(client, rows)
    assert (await run_reads.family_of_run(org, "old")) is None
    assert not (await run_reads.reads_of(org, "run:old")).recorded
    with pytest.raises(NotFoundError) as refused:
        await run_handlers._check_parent(org, "old", BOT)
    assert refused.value.message == NO_RUN


@pytest.mark.oldest_clickhouse
@pytest.mark.parametrize(
    ("where", "params", "index"),
    [
        pytest.param(NS_EQ, {"ns": "r1"}, "ns_bloom", id="namespace"),
        pytest.param(
            ns_list_predicate(NS_EQ), {"ns": ["r1", "r2"]}, "ns_bloom", id="namespace-list"
        ),
        pytest.param(RUN_READ_READER, {"spellings": ["p1@example.com"]}, "user_bloom", id="user"),
        pytest.param(
            table_session_pred(steps_ledgers.RUN_READS_TABLE),
            {"ns": "r1", "sid": "s1"},
            "session_bloom",
            id="session",
        ),
        pytest.param(
            steps_ledgers.SPEAKER_READS[steps_ledgers.RUN_READS_TABLE],
            {"ns": ["r1"], "sp": ["p1@example.com"]},
            "user_bloom",
            id="person",
        ),
    ],
)
async def test_a_read_under_each_step_filter_is_pruned_by_its_skip_index(
    client: Any, raw: Any, where: str, params: dict[str, Any], index: str
) -> None:
    """The filter is the step's own, for each step of `steps_ledgers` that deletes run
    reads: a namespace's, a list of namespaces', a user's, a session's and a person's. The
    plan is read over a row of the case's own org, for a statement that reads a column: a
    table with no part answers a plan that reads nothing, and a count the primary key
    answers alone reads no part, so neither plan names an index."""
    org = unique_org("runreads")
    await _seed(client, [_read(org, "run:x0", "r1", BOT)])
    plan = "\n".join(
        str(r[0])
        for r in raw.query(
            "EXPLAIN indexes = 1 SELECT run_key FROM loom.run_reads"
            f" WHERE org = {{org:String}} AND {where}",
            parameters={"org": org, **params},
        ).result_rows
    )
    assert index in plan


async def _get(world: World, caller: str, ns: str, *, run: str = "") -> None:
    """`caller` reads a memory of `ns`, under `run` when named."""
    body = {"namespace": ns, "agent": "label-world", "memory_key": "plan"}
    r = await world.read_as(caller, "memory.get", body, run=run)
    assert r.status_code == 200, r.text[:300]


def _token_run(world: World, caller: str, delegator: str = "") -> str:
    return f"tok:{world.jti[caller]}:{delegator}:"


async def test_a_bot_s_reads_under_its_run_go_under_the_run_and_its_token(
    world: World, raw: Any
) -> None:
    run = await world.run_begin("x", "c")
    await _get(world, "x", "r1", run=run)
    got = await run_reads.reads_of(world.org, f"run:{run}")
    assert got.begin is not None and got.begin.family == world.subject("x")
    assert got.entries == frozenset({"r1#0"})
    mine = await run_reads.reads_of(world.org, _token_run(world, "x"))
    assert mine.entries == frozenset({"r1#0"}) and mine.audiences == frozenset({""})
    # Reading as p1 under the same run: the bot's family, and p1's delegation token run.
    await _get(world, "p1_via_x", "r1", run=run)
    for_p1 = _token_run(world, "p1_via_x", delegator="p1@example.com")
    assert (await run_reads.reads_of(world.org, for_p1)).entries == frozenset({"r1#0"})
    assert await _count(raw, world.org, f"run_key = 'run:{run}' AND kind = 'read'") == 2
    # p1's erasure takes the reads made for them, and leaves the run's record of the
    # bot's own read of the same namespace.
    await steps_ledgers.delete_run_reads_by_user(world.org, ["P1@example.com"])
    assert await _count(raw, world.org, "has(subjects, 'p1@example.com')") == 0
    assert (await run_reads.reads_of(world.org, f"run:{run}")).entries == frozenset({"r1#0"})


async def test_a_header_naming_another_family_s_run_adds_nothing_to_it(
    world: World, raw: Any
) -> None:
    run = await world.run_begin("x", "c")
    await _get(world, "p1", "r1", run=run)
    assert await _count(raw, world.org, f"run_key = 'run:{run}' AND kind != 'begin'") == 0
    # p1 has no session run here: the read goes to no key.
    assert await _count(raw, world.org, "family = 'p1@example.com'") == 0


async def test_a_header_naming_another_org_s_run_is_no_run(world: World, raw: Any) -> None:
    other, run = unique_org("runreads"), uuid.uuid4().hex
    x = principal_of(Claims(world.subject("x"), token_id="jti-other", is_service_account=True))
    assert x is not None
    await run_reads.begin(other, run, x)
    await _get(world, "x", "r1", run=run)
    assert await _count(raw, world.org, f"run_key = 'run:{run}'") == 0
    assert await _count(raw, world.org, f"run_key = '{_token_run(world, 'x')}'") == 1
    assert await _count(raw, other, "kind != 'begin'") == 0


async def test_under_no_run_only_a_bot_that_can_write_records_under_its_token(
    world: World, raw: Any
) -> None:
    """A person, a personal agent and a read-only bot without a companion add no row; the
    bot and the minted subject, which can write, record under their tokens."""
    for caller in ("x", "ro", "p1", "p1_agent", "minted"):
        await _get(world, caller, "c")
    rows = raw.query(
        "SELECT family, run_key FROM loom.run_reads WHERE org = {org:String} ORDER BY family",
        parameters={"org": world.org},
    ).result_rows
    assert sorted(rows) == sorted(
        [
            (world.subject("minted"), _token_run(world, "minted")),
            (world.subject("x"), _token_run(world, "x")),
        ]
    )
