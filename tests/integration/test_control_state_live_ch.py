"""The control-state contract (`server.core.control_state.ControlStore`) on every backend: a key
changes only by compare-and-set on its revision and incarnation, and two writers racing on one
key resolve by it.

One suite, two worlds: the KeeperMap backend on the ClickHouse the run points at (a server with
Keeper, or, under `tests/integration/_lite_server.py` with `LOOM_IT_LITE=1`, Loom Lite's embedded
chDB through its HTTP shim: the same test, no chDB code here) and the Postgres backend on a
database of its own (`LOOM_PG_DSN`: skipped without one). A write that read an older value than
the key holds changes nothing; of two writers that read one value one lands and the other decides
again, with no lost update. A key deleted and created again is another incarnation: a write or
delete that read the first one is refused.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core.control_state import (
    Change,
    ControlStore,
    KeeperControlState,
    Versioned,
    keep,
    mutate,
    register_dead,
    sweep_dead,
    write,
)
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@contextlib.asynccontextmanager
async def _keeper() -> AsyncIterator[ControlStore]:
    from server.core.ch import get_client

    await get_client().connect()
    yield KeeperControlState()


@contextlib.asynccontextmanager
async def _postgres(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ControlStore]:
    from server.core import pg
    from server.core.pg_control_state import PgControlState

    async with own_database() as dsn:
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield PgControlState()
        finally:
            await pg.close_pool()


@pytest.fixture(params=["keeper", "postgres"])
async def store(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ControlStore]:
    if request.param == "keeper":
        request.getfixturevalue("ch_client")
        world = _keeper()
    else:
        world = _postgres(monkeypatch)
    async with world as backend:
        yield backend


def _key() -> str:
    return f"live-test:{unique_org('cs')}:{os.urandom(8).hex()}"


async def test_a_key_is_created_once_and_a_write_that_read_an_older_value_changes_nothing(
    store: ControlStore,
) -> None:
    key = _key()
    assert await store.read(key) is None
    assert await store.create(key, {"n": 0}) is True
    created = await store.read(key)
    assert created is not None and created.rev == 1 and created.gen
    assert await store.create(key, {"n": 99}) is False, "a second create loses"
    assert await store.cas(key, 1, created.gen, {"n": 1}) is True
    assert await store.cas(key, 1, created.gen, {"n": 2}) is False, "read at rev 1, key at rev 2"
    assert await store.cas(_key(), 1, created.gen, {"n": 3}) is False, "no such key"
    got = await store.read(key)
    assert got is not None and (got.rev, got.gen, got.body["n"]) == (2, created.gen, 1)
    assert [v.key for v in await store.read_prefix(key)] == [key]
    assert await store.read_prefix(key + "-no") == []
    assert await store.delete_if(key, 1, created.gen) is False, "gone only at the revision read"
    assert await store.delete_if(key, 2, created.gen) is True and await store.read(key) is None


async def test_a_recreated_key_is_another_incarnation_and_stale_writes_are_refused(
    store: ControlStore,
) -> None:
    key = _key()
    assert await store.create(key, {"n": 0})
    first = await store.read(key)
    assert first is not None and first.gen
    assert await store.delete_if(key, first.rev, first.gen) is True
    assert await store.create(key, {"n": 5})
    second = await store.read(key)
    assert second is not None and second.rev == 1
    assert second.gen != first.gen, "erase and recreate is another incarnation"
    assert await store.cas(key, first.rev, first.gen, {"n": 9}) is False
    assert await store.delete_if(key, first.rev, first.gen) is False
    now = await store.read(key)
    assert now is not None and now.gen == second.gen and now.body["n"] == 5
    assert await store.cas(key, second.rev, second.gen, {"n": 6}) is True
    final = await store.read(key)
    assert final is not None and final.rev == 2 and final.body["n"] == 6


async def test_two_writers_that_read_one_value_one_lands_and_the_other_decides_again(
    store: ControlStore,
) -> None:
    key = _key()
    assert await store.create(key, {"n": 0})
    both_read = asyncio.Barrier(2)
    decided = {"a": 0, "b": 0}

    def increment(who: str) -> Any:
        async def decide(cur: Versioned | None) -> Change[int]:
            assert cur is not None
            decided[who] += 1
            if decided[who] == 1:
                await both_read.wait()  # both have read rev 1 before either writes
            return write({**cur.body, "n": cur.body["n"] + 1}, cur.body["n"])

        return decide

    a, b = await asyncio.gather(
        mutate(store, key, increment("a")), mutate(store, key, increment("b"))
    )
    got = await store.read(key)
    assert got is not None and got.body["n"] == 2, "no update was lost"
    assert got.rev == 3, "two writes landed, one revision each"
    assert sorted(decided.values()) == [1, 2], "the one that lost decided again"
    assert {a.result, b.result} == {0, 1}, "the loser decided from the winner's value"


async def test_many_writers_on_one_key_lose_no_update(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"n": 0})
    lost = 0
    real = type(store).cas

    async def counting(self: Any, k: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        nonlocal lost
        landed = await real(self, k, rev, gen, body)
        lost += 0 if landed else 1
        return landed

    type(store).cas = counting  # type: ignore[method-assign]
    try:

        async def decide(cur: Versioned | None) -> Change[None]:
            assert cur is not None
            return write({**cur.body, "n": cur.body["n"] + 1}, None)

        async def writer() -> None:
            for _ in range(10):
                await mutate(store, key, decide)

        await asyncio.gather(*(writer() for _ in range(8)))
    finally:
        type(store).cas = real  # type: ignore[method-assign]
    got = await store.read(key)
    assert got is not None and got.body["n"] == 80 and got.rev == 81
    assert lost > 0, "eight writers on one key raced and the losers decided again"


async def test_a_decision_that_writes_nothing_leaves_the_revision(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"n": 0})

    async def decide(cur: Versioned | None) -> Change[str]:
        return keep("already so")

    done = await mutate(store, key, decide)
    assert (done.result, done.rev) == ("already so", 1)


async def test_two_creations_of_one_key_meet_and_one_lands(store: ControlStore) -> None:
    key = _key()
    both = asyncio.Barrier(2)

    def creator(who: str) -> Any:
        calls = 0

        async def decide(cur: Versioned | None) -> Change[str]:
            nonlocal calls
            calls += 1
            if calls == 1:
                await both.wait()  # both read no key before either creates
            return write({"who": who}, "created") if cur is None else keep("found")

        return decide

    one, other = await asyncio.gather(
        mutate(store, key, creator("a")), mutate(store, key, creator("b"))
    )
    assert sorted([one.result, other.result]) == ["created", "found"]


async def test_a_feature_sweeps_the_keys_it_lets_die(store: ControlStore) -> None:
    prefix = f"sweep-test:{os.urandom(4).hex()}:"
    a, b = prefix + "a", prefix + "b"
    assert await store.create(a, {"dead": True}) and await store.create(b, {"dead": False})

    async def is_dead(doc: Versioned) -> bool:
        return bool(doc.body["dead"])

    register_dead(prefix, is_dead)
    try:
        from server.core import control_state as cs

        original = cs.control_state
        cs.control_state = lambda _ch=None: store  # type: ignore[assignment]
        try:
            assert await sweep_dead() >= 1
        finally:
            cs.control_state = original
    finally:
        from server.core.control_state import _DEAD

        _DEAD.pop(prefix, None)
    assert await store.read(a) is None and await store.read(b) is not None
