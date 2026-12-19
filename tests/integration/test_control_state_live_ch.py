"""The control-state contract (`server.core.control_state.ControlStore`) on every backend: a key
changes only by compare-and-set on its revision and incarnation, and two writers racing on one
key resolve by it.

One suite, two worlds: the KeeperMap backend on the ClickHouse the run points at (a server with
Keeper, or, under `tests/integration/_lite_server.py` with `LOOM_IT_LITE=1`, Loom Lite's embedded
chDB through its HTTP shim: the same test, no chDB code here) and the Postgres backend on a
database of its own (`LOOM_PG_DSN`: skipped without one). A write that read an older value than
the key holds changes nothing; of two writers that read one value one lands and the other decides
again, with no lost update. A delete is a tombstone: the key reads as gone, its revision keeps
climbing when create revives it, the revived key is another incarnation, and a write or delete
that read the first one is refused.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import election_fence
from server.core.control_state import (
    TOMBSTONE_BODY,
    Change,
    ControlStore,
    Done,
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

    client = get_client()
    await client.connect()
    try:
        yield KeeperControlState()
    finally:
        await client.disconnect()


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
    assert await store.create(key, {"n": 0}) == 1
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
    assert first is not None and first.rev == 1 and first.gen
    assert await store.delete_if(key, first.rev, first.gen) is True
    assert await store.read(key) is None, "a tombstone reads as gone"
    tomb_rev = first.rev + 1
    assert await store.create(key, {"n": 5}) == tomb_rev + 1
    second = await store.read(key)
    assert second is not None and second.gen != first.gen, "revive is another incarnation"
    assert second.rev == tomb_rev + 1, "the revision keeps climbing across delete and revive"
    assert await store.cas(key, first.rev, first.gen, {"n": 9}) is False
    assert await store.cas(key, tomb_rev, first.gen, {"n": 9}) is False
    assert await store.delete_if(key, first.rev, first.gen) is False
    assert await store.delete_if(key, tomb_rev, first.gen) is False
    now = await store.read(key)
    assert now is not None and now.gen == second.gen and now.body["n"] == 5
    assert await store.cas(key, second.rev, second.gen, {"n": 6}) is True
    final = await store.read(key)
    assert final is not None and final.rev == second.rev + 1 and final.body["n"] == 6


async def test_two_writers_that_read_one_value_one_lands_and_the_other_decides_again(
    store: ControlStore,
) -> None:
    key = _key()
    assert await store.create(key, {"n": 0, "ids": [], "results": {}})
    both_read = asyncio.Barrier(2)
    decided = {"a": 0, "b": 0}

    def increment(who: str) -> Any:
        async def decide(cur: Versioned | None) -> Change[int]:
            assert cur is not None
            decided[who] += 1
            if decided[who] == 1:
                await both_read.wait()  # both have read rev 1 before either writes
            ids = list(cur.body["ids"])
            if who in ids:
                return keep(cur.body["results"][who])  # this writer's write already landed
            n = cur.body["n"]
            return write(
                {
                    **cur.body,
                    "n": n + 1,
                    "ids": [*ids, who],
                    "results": {**cur.body["results"], who: n},
                },
                n,
            )

        return decide

    a, b = await asyncio.gather(
        mutate(store, key, increment("a")), mutate(store, key, increment("b"))
    )
    got = await store.read(key)
    assert got is not None and got.body["n"] == 2, "no update was lost"
    assert got.rev == 3, "two distinct writes landed, one revision each"
    assert sorted(got.body["ids"]) == ["a", "b"], "each writer recorded its ID in the body"
    assert sorted(got.body["results"].values()) == [0, 1], "each writer recorded its own result"
    assert min(decided.values()) >= 1, "each writer decided at least once (a retry may re-decide)"
    assert {a.result, b.result} == {0, 1}, "the loser decided from the winner's value"


async def test_many_writers_on_one_key_lose_no_update(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"ids": []})
    lost = 0
    real = type(store).cas

    async def counting(self: Any, k: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        nonlocal lost
        landed = await real(self, k, rev, gen, body)
        lost += 0 if landed else 1
        return landed

    type(store).cas = counting  # type: ignore[method-assign]
    try:

        def decide_for(uid: str) -> Any:
            async def decide(cur: Versioned | None) -> Change[None]:
                assert cur is not None
                ids = list(cur.body["ids"])
                if uid in ids:
                    return keep(None)
                return write({"ids": [*ids, uid]}, None)

            return decide

        async def writer(who: int) -> None:
            for i in range(10):
                await mutate(store, key, decide_for(f"{who}-{i}"))

        await asyncio.gather(*(writer(w) for w in range(8)))
    finally:
        type(store).cas = real  # type: ignore[method-assign]
    got = await store.read(key)
    assert got is not None and got.rev == 81
    assert sorted(got.body["ids"]) == sorted(f"{w}-{i}" for w in range(8) for i in range(10))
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
            # the sweep is leader-only code: the Postgres backend fences its deletes
            # by the term, so this test elects the unfenced shape explicitly (the
            # production default stays the fail-closed NO_TERM).
            assert await sweep_dead(term=election_fence.UNFENCED) >= 1
        finally:
            cs.control_state = original
    finally:
        from server.core.control_state import _DEAD

        _DEAD.pop(prefix, None)
    assert await store.read(a) is None and await store.read(b) is not None


async def test_a_deferred_key_is_kept_and_the_next_sweep_judges_it(
    store: ControlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import control_state as cs

    prefix = f"sweep-defer:{unique_org('cs')}:{os.urandom(4).hex()}:"
    a, b = prefix + "a", prefix + "b"
    assert await store.create(a, {"dead": True}) == 1
    assert await store.create(b, {"dead": True}) == 1
    defer = {"b": True}

    async def is_dead(doc: Versioned) -> bool:
        if doc.key == b and defer["b"]:
            raise cs.SweepDeferred("budget spent")
        return bool(doc.body["dead"])

    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: store)
    cs.register_dead(prefix, is_dead)
    assert await cs.sweep_dead(max_docs=10, budget_s=30.0, term=election_fence.UNFENCED) == 1
    assert await store.read(a) is None
    assert await store.read(b) is not None, "the deferred key was passed over or deleted"
    defer["b"] = False
    assert await cs.sweep_dead(max_docs=10, budget_s=30.0, term=election_fence.UNFENCED) == 1
    assert await store.read(b) is None, "the next sweep did not resume at the deferred key"


async def test_a_sweep_budget_defers_without_starving_the_keys_behind_it(
    store: ControlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import control_state as cs

    prefix = f"sweep-budget:{unique_org('cs')}:{os.urandom(4).hex()}:"
    live_keys = [prefix + f"k{i}" for i in range(4)]
    dead_keys = [prefix + f"k{i}" for i in range(4, 7)]
    for key in live_keys:
        assert await store.create(key, {"dead": False}) == 1
    for key in dead_keys:
        assert await store.create(key, {"dead": True}) == 1
    judged = {"n": 0}

    async def is_dead(doc: Versioned) -> bool:
        if judged["n"] >= 2:
            raise cs.SweepDeferred("budget spent")
        judged["n"] += 1
        return bool(doc.body["dead"])

    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: store)
    cs.register_dead(prefix, is_dead)
    for _ in range(4):
        judged["n"] = 0
        await cs.sweep_dead(max_docs=100, budget_s=30.0, term=election_fence.UNFENCED)
    for key in dead_keys:
        assert await store.read(key) is None, f"{key} starved behind the budget"
    for key in live_keys:
        assert await store.read(key) is not None, f"{key} was wrongly deleted"


async def test_a_deferral_on_the_first_key_of_a_page_keeps_the_cursor_before_it(
    store: ControlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import control_state as cs

    prefix = f"sweep-defer-first:{unique_org('cs')}:{os.urandom(4).hex()}:"
    keys = [prefix + f"k{i}" for i in range(4)]
    for key in keys:
        assert await store.create(key, {"dead": True}) == 1
    judged: list[str] = []
    defer = {"k0": True}

    async def is_dead(doc: Versioned) -> bool:
        judged.append(doc.key)
        if doc.key == keys[0] and defer["k0"]:
            raise cs.SweepDeferred("budget spent")
        return True

    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: store)
    cs.register_dead(prefix, is_dead)
    assert await cs.sweep_dead(max_docs=2, budget_s=30.0, term=election_fence.UNFENCED) == 0
    assert judged == [keys[0]], "the page went past a deferred first key"
    assert cs._sweep_cursor == (0, None)
    assert all([await store.read(key) is not None for key in keys])

    defer["k0"] = False
    judged.clear()
    assert await cs.sweep_dead(max_docs=2, budget_s=30.0, term=election_fence.UNFENCED) == 2
    assert judged == keys[:2]
    assert await store.read(keys[0]) is None and await store.read(keys[1]) is None
    assert await store.read(keys[2]) is not None
    assert cs._sweep_cursor == (0, keys[1])


async def test_a_deferral_on_the_last_key_of_a_page_resumes_at_it(
    store: ControlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import control_state as cs

    prefix = f"sweep-defer-last:{unique_org('cs')}:{os.urandom(4).hex()}:"
    keys = [prefix + f"k{i}" for i in range(4)]
    for i, key in enumerate(keys):
        assert await store.create(key, {"dead": i != 0}) == 1
    judged: list[str] = []
    defer = {"k1": True}

    async def is_dead(doc: Versioned) -> bool:
        judged.append(doc.key)
        if doc.key == keys[1] and defer["k1"]:
            raise cs.SweepDeferred("budget spent")
        return bool(doc.body["dead"])

    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: store)
    cs.register_dead(prefix, is_dead)
    assert await cs.sweep_dead(max_docs=2, budget_s=30.0, term=election_fence.UNFENCED) == 0
    assert judged == keys[:2]
    assert cs._sweep_cursor == (0, keys[0])
    assert all([await store.read(key) is not None for key in keys])

    defer["k1"] = False
    judged.clear()
    assert await cs.sweep_dead(max_docs=2, budget_s=30.0, term=election_fence.UNFENCED) == 2
    assert judged == keys[1:3], "the next sweep did not resume at the deferred last key"
    assert await store.read(keys[0]) is not None
    assert await store.read(keys[1]) is None and await store.read(keys[2]) is None
    assert await store.read(keys[3]) is not None
    assert cs._sweep_cursor == (0, keys[2])


async def test_a_forever_deferring_key_yields_to_later_keys_and_prefixes(
    store: ControlStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.core import control_state as cs

    base = f"sweep-starve:{unique_org('cs')}:{os.urandom(4).hex()}:"
    p, q = base + "p:", base + "q:"
    p_keys = [p + f"k{i}" for i in range(6)]
    q_key = q + "k0"
    for key in [*p_keys, q_key]:
        assert await store.create(key, {"dead": True}) == 1
    p_judged: list[str] = []

    async def p_dead(doc: Versioned) -> bool:
        p_judged.append(doc.key)
        if doc.key == p_keys[0]:
            raise cs.SweepDeferred("budget spent")
        return True

    async def q_dead(doc: Versioned) -> bool:
        return True

    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DEFERRALS", 3)
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: store)
    cs.register_dead(p, p_dead)
    cs.register_dead(q, q_dead)
    with caplog.at_level("WARNING"):
        assert await cs.sweep_dead(max_docs=100, budget_s=30.0, term=election_fence.UNFENCED) == 1
        assert await store.read(q_key) is None, "the later prefix was starved"
        assert p_judged == [p_keys[0]]
        assert all([await store.read(key) is not None for key in p_keys])
        assert await cs.sweep_dead(max_docs=100, budget_s=30.0, term=election_fence.UNFENCED) == 0
        assert p_judged == [p_keys[0]] * 2
        assert await cs.sweep_dead(max_docs=100, budget_s=30.0, term=election_fence.UNFENCED) == 5
        assert p_judged == [p_keys[0]] * 3 + p_keys[1:]
        assert await store.read(p_keys[0]) is not None, "the deferring key was deleted"
        assert all([await store.read(key) is None for key in p_keys[1:]])
        assert await cs.sweep_dead(max_docs=100, budget_s=30.0, term=election_fence.UNFENCED) == 0
        assert p_judged == [p_keys[0]] * 3 + p_keys[1:] + [p_keys[0]], (
            "the key was not retried on wrap"
        )
        assert await store.read(p_keys[0]) is not None
    warnings = [r.getMessage() for r in caplog.records if "stepping past" in r.getMessage()]
    assert len(warnings) == 1 and p_keys[0] in warnings[0] and p in warnings[0]


async def test_a_deferral_on_a_different_key_resets_the_consecutive_count(
    store: ControlStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.core import control_state as cs

    base = f"sweep-reset:{unique_org('cs')}:{os.urandom(4).hex()}:"
    p, q = base + "p:", base + "q:"
    p_key, q_key = p + "k0", q + "k0"
    assert await store.create(p_key, {"dead": True}) == 1
    assert await store.create(q_key, {"dead": True}) == 1
    judged: list[str] = []

    async def always_defers(doc: Versioned) -> bool:
        judged.append(doc.key)
        raise cs.SweepDeferred("budget spent")

    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DEFERRALS", 3)
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: store)
    cs.register_dead(p, always_defers)
    cs.register_dead(q, always_defers)
    with caplog.at_level("WARNING"):
        await cs.sweep_dead(max_docs=10, budget_s=30.0, term=election_fence.UNFENCED)
        assert cs._sweep_defer == {0: (p_key, 1), 1: (q_key, 1)}
        await cs.sweep_dead(max_docs=10, budget_s=30.0, term=election_fence.UNFENCED)
    assert judged == [p_key, q_key, q_key, p_key]
    assert cs._sweep_defer == {0: (p_key, 2), 1: (q_key, 2)}, (
        "the deferral counts were not kept per prefix"
    )
    assert not [r for r in caplog.records if "stepping past" in r.getMessage()]
    assert await store.read(p_key) is not None and await store.read(q_key) is not None


async def test_two_prefixes_each_with_a_stuck_key_still_progress(
    store: ControlStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.core import control_state as cs

    base = f"sweep-two-stuck:{unique_org('cs')}:{os.urandom(4).hex()}:"
    p, q = base + "p:", base + "q:"
    p_keys = [p + f"k{i}" for i in range(4)]
    q_keys = [q + f"k{i}" for i in range(4)]
    for key in [*p_keys, *q_keys]:
        assert await store.create(key, {"dead": True}) == 1
    stuck = {p_keys[0], q_keys[0]}

    async def is_dead(doc: Versioned) -> bool:
        if doc.key in stuck:
            raise cs.SweepDeferred("budget spent")
        return True

    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DEFERRALS", 3)
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: store)
    for m in (cs._sweep_retry, cs._sweep_defer):
        m.clear()
    cs.register_dead(p, is_dead)
    cs.register_dead(q, is_dead)
    with caplog.at_level("WARNING"):
        for _ in range(12):
            await cs.sweep_dead(max_docs=100, budget_s=30.0, term=election_fence.UNFENCED)
    assert [await store.read(key) for key in [*p_keys[1:], *q_keys[1:]]] == [None] * 6
    assert await store.read(p_keys[0]) is not None
    assert await store.read(q_keys[0]) is not None
    warnings = [r.getMessage() for r in caplog.records if "stepping past" in r.getMessage()]
    assert len(warnings) == 2


async def test_a_live_verdict_clears_the_deferral_count(
    store: ControlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import control_state as cs

    prefix = f"sweep-live-clear:{unique_org('cs')}:{os.urandom(4).hex()}:"
    keys = [prefix + f"k{i}" for i in range(3)]
    for key in keys:
        assert await store.create(key, {"dead": False}) == 1
    script = iter(["defer", "defer", "live", "defer"])
    mode = {"k0": "live"}

    async def is_dead(doc: Versioned) -> bool:
        if doc.key == keys[0]:
            if mode["k0"] == "defer":
                raise cs.SweepDeferred("budget spent")
            return False
        return False

    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DEFERRALS", 3)
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: store)
    for m in (cs._sweep_retry, cs._sweep_defer):
        m.clear()
    cs.register_dead(prefix, is_dead)
    states = []
    for step in script:
        mode["k0"] = step
        cs._sweep_cursor = (0, None)
        cs._sweep_retry.clear()
        await cs.sweep_dead(max_docs=10, budget_s=30.0, term=election_fence.UNFENCED)
        states.append(dict(cs._sweep_defer))
    assert states == [{0: (keys[0], 1)}, {0: (keys[0], 2)}, {}, {0: (keys[0], 1)}], (
        f"a deferral after a live verdict counted as consecutive: {states}"
    )
    assert all([await store.read(key) is not None for key in keys])


async def test_a_key_stepped_past_on_the_last_key_of_a_page_resumes_on_the_next_page(
    store: ControlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import control_state as cs

    prefix = f"sweep-step-last:{unique_org('cs')}:{os.urandom(4).hex()}:"
    keys = [prefix + f"k{i}" for i in range(4)]
    for key in keys:
        assert await store.create(key, {"dead": True}) == 1
    judged: list[str] = []

    async def is_dead(doc: Versioned) -> bool:
        judged.append(doc.key)
        if doc.key == keys[1]:
            raise cs.SweepDeferred("budget spent")
        return True

    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DEFERRALS", 1)
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: store)
    cs.register_dead(prefix, is_dead)
    assert await cs.sweep_dead(max_docs=2, budget_s=30.0, term=election_fence.UNFENCED) == 1
    assert judged == keys[:2]
    assert cs._sweep_cursor == (0, keys[1]), "the page did not end after the stepped-past key"
    assert await cs.sweep_dead(max_docs=2, budget_s=30.0, term=election_fence.UNFENCED) == 2
    assert judged == keys, "the next page did not resume after the stepped-past key"
    assert [await store.read(key) is None for key in keys] == [True, False, True, True]


async def test_a_deferral_on_the_first_key_of_a_later_page_is_stepped_past_at_the_bound(
    store: ControlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import control_state as cs

    prefix = f"sweep-step-first:{unique_org('cs')}:{os.urandom(4).hex()}:"
    keys = [prefix + f"k{i}" for i in range(4)]
    for key in keys:
        assert await store.create(key, {"dead": True}) == 1
    judged: list[str] = []

    async def is_dead(doc: Versioned) -> bool:
        judged.append(doc.key)
        if doc.key == keys[2]:
            raise cs.SweepDeferred("budget spent")
        return True

    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "SWEEP_DEAD_MAX_DEFERRALS", 2)
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: store)
    cs.register_dead(prefix, is_dead)
    assert await cs.sweep_dead(max_docs=2, budget_s=30.0, term=election_fence.UNFENCED) == 2
    assert cs._sweep_cursor == (0, keys[1])
    assert await cs.sweep_dead(max_docs=2, budget_s=30.0, term=election_fence.UNFENCED) == 0
    assert cs._sweep_cursor == (0, keys[1]), "a deferred first key of a page was paged past"
    assert cs._sweep_defer == {0: (keys[2], 1)}
    assert await cs.sweep_dead(max_docs=2, budget_s=30.0, term=election_fence.UNFENCED) == 1
    assert judged == [keys[0], keys[1], keys[2], keys[2], keys[3]]
    assert await store.read(keys[2]) is not None, "the stepped-past key was deleted"
    assert await store.read(keys[3]) is None


async def test_read_prefix_skips_tombstones_and_pages_in_key_order(store: ControlStore) -> None:
    prefix = f"live-prefix:{unique_org('cs')}:{os.urandom(4).hex()}:"
    a, b, c = prefix + "a", prefix + "b", prefix + "c"
    for key in (c, a, b):
        assert await store.create(key, {"n": key[-1]})
    middle = await store.read(b)
    assert middle is not None
    assert await store.delete_if(b, middle.rev, middle.gen) is True
    assert [v.key for v in await store.read_prefix(prefix)] == [a, c]
    assert [v.key for v in await store.read_prefix(prefix, limit=1)] == [a]
    assert [v.key for v in await store.read_prefix(prefix, limit=10, after_key=a)] == [c]
    assert await store.read(b) is None


async def test_a_sweep_continues_past_a_live_page_into_the_next_prefix(
    store: ControlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import control_state as cs

    base = f"sweep-page:{unique_org('cs')}:{os.urandom(4).hex()}:"
    prefix1, prefix2 = base + "a:", base + "b:"
    live = [prefix1 + f"{i:02d}" for i in range(4)]
    dead1, dead2 = prefix1 + "zz", prefix2 + "a"
    for key in live:
        assert await store.create(key, {"dead": False})
    assert await store.create(dead1, {"dead": True})
    assert await store.create(dead2, {"dead": True})

    async def is_dead(doc: Versioned) -> bool:
        return bool(doc.body["dead"])

    monkeypatch.setattr(cs, "_DEAD", {})
    monkeypatch.setattr(cs, "control_state", lambda _ch=None: store)
    cs.register_dead(prefix1, is_dead)
    cs.register_dead(prefix2, is_dead)
    for _ in range(6):
        await cs.sweep_dead(max_docs=2, budget_s=30.0, term=election_fence.UNFENCED)
    assert await store.read(dead1) is None and await store.read(dead2) is None
    for key in live:
        assert await store.read(key) is not None


async def test_a_deleted_key_keeps_its_keeper_row_as_a_tombstone(ch_client: Any) -> None:
    from server.core.ch import get_client
    from server.core.control_state import TOMBSTONE_JSON

    key = _key()
    async with _keeper() as store:
        assert await store.create(key, {"n": 0})
        doc = await store.read(key)
        assert doc is not None
        assert await store.delete_if(key, doc.rev, doc.gen) is True
        row = await get_client().query_one(
            "SELECT rev, gen, body FROM loom.control_state WHERE key = {key:String}",
            {"key": key},
        )
    assert row is not None, "the physical KeeperMap key is kept"
    assert (int(row["rev"]), str(row["gen"]), str(row["body"])) == (
        doc.rev + 1,
        doc.gen,
        TOMBSTONE_JSON,
    )


async def test_a_decision_returning_the_same_body_leaves_the_revision(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"n": 0})

    async def same(cur: Versioned | None) -> Change[str]:
        assert cur is not None
        return write({**cur.body}, "same")

    done = await mutate(store, key, same)
    assert (done.result, done.rev) == ("same", 1)
    got = await store.read(key)
    assert got is not None and got.rev == 1


async def test_a_decision_returning_the_same_large_number_leaves_the_revision(
    store: ControlStore,
) -> None:
    """Review 4970216705: Postgres jsonb reads `1e20` back as the integer
    100000000000000000000; the same decision is a no-op on every backend."""
    key = _key()
    assert await store.create(key, {"n": 1e20}) == 1

    async def same(cur: Versioned | None) -> Change[str]:
        assert cur is not None
        return write({"n": 1e20}, "same")

    done = await mutate(store, key, same)
    assert (done.result, done.rev) == ("same", 1)
    got = await store.read(key)
    assert got is not None and got.rev == 1


_TRICKY_BODIES: list[tuple[str, dict[str, Any]]] = [
    ("negative_zero", {"n": -0.0}),
    ("exponent_integral", {"n": 1e20}),
    ("unit_float", {"n": 1.0}),
    ("large_integer", {"n": 2**53 + 1}),
    ("small_fraction", {"n": 1e-7}),
    ("extreme_integral", {"n": 1e308}),
    ("subnormal", {"n": 5e-324}),
    ("large_float", {"n": float(2**53 + 2)}),
    ("negative_zero_integer", {"n": -0}),
    ("booleans_in_list", {"xs": [True, 1, False, 0, 1.0, 0.0]}),
    (
        "nested",
        {
            "m": {"xs": [-0.0, 1e20, 1.0, 2**53 + 1, 1e-7]},
            "k": [{"n": -0.0}, {"n": 1e20}],
        },
    ),
]


@pytest.mark.parametrize(("name", "body"), _TRICKY_BODIES, ids=[name for name, _ in _TRICKY_BODIES])
async def test_a_tricky_number_body_round_trips_without_a_second_write(
    store: ControlStore, name: str, body: dict[str, Any]
) -> None:
    """A number the backend reads back in another spelling (`-0.0` as `0.0`, `1e20` as
    the integer 100000000000000000000) is still the same body: the same decision twice
    leaves the revision at 1, nested in lists and maps too."""
    key = _key()
    assert await store.create(key, body) == 1
    for _ in range(2):

        async def same(cur: Versioned | None, body: dict[str, Any] = body) -> Change[str]:
            assert cur is not None
            return write(body, "same")

        assert await mutate(store, key, same) == Done("same", 1)
    final = await store.read(key)
    assert final is not None and final.rev == 1, f"{name} wrote again after the round trip"


async def test_a_number_body_reads_back_in_the_canonical_form_on_every_backend(
    store: ControlStore,
) -> None:
    key = _key()
    assert await store.create(key, {"z": [-0.0, 1e20, 1.0, 2**53 + 1, 1e-7]}) == 1
    got = await store.read(key)
    assert got is not None
    z = got.body["z"]
    assert z == [0.0, 100000000000000000000, 1.0, 2**53 + 1, 1e-7]
    assert [type(v) for v in z] == [float, int, float, int, float]
    assert str(z[0]) == "0.0", "a floating zero has no sign on either backend"


async def test_a_boolean_stays_distinct_from_a_number_across_the_numeric_round_trip(
    store: ControlStore,
) -> None:
    key = _key()
    assert await store.create(key, {"n": 1e20}) == 1

    async def to_bool(cur: Versioned | None) -> Change[str]:
        assert cur is not None
        return write({"n": True}, "bool")

    done = await mutate(store, key, to_bool)
    assert (done.result, done.rev) == ("bool", 2)
    got = await store.read(key)
    assert got is not None and got.body == {"n": True}

    async def same_bool(cur: Versioned | None) -> Change[str]:
        assert cur is not None
        return write({"n": True}, "still")

    done = await mutate(store, key, same_bool)
    assert (done.result, done.rev) == ("still", 2)


@pytest.mark.parametrize(
    ("name", "body", "path"),
    [
        ("int_key", {1: "a"}, "$[1]"),
        ("bool_key", {True: "a"}, "$[True]"),
        ("none_key", {None: "a"}, "$[None]"),
        ("float_key", {1.5: "a"}, "$[1.5]"),
        ("nested", {"m": {"xs": [{"k": {0: "a"}}]}}, "$.m.xs[0].k[0]"),
        ("mixed_keys", {1: "a", "b": 2}, "$[1]"),
    ],
)
async def test_non_string_object_keys_are_refused_on_every_write_entry(
    store: ControlStore, name: str, body: dict[str, Any], path: str
) -> None:
    key = _key()
    assert await store.read(key) is None
    with pytest.raises(ValueError) as err:
        await store.create(key, body)
    assert path in str(err.value) and "must be a string" in str(err.value)
    assert await store.read(key) is None, f"{name}: a refused create wrote"

    assert await store.create(key, {"n": 0}) == 1
    doc = await store.read(key)
    assert doc is not None
    with pytest.raises(ValueError):
        await store.cas(key, doc.rev, doc.gen, body)
    now = await store.read(key)
    assert now is not None and (now.rev, now.body) == (doc.rev, {"n": 0})

    async def bad(_cur: Versioned | None) -> Change[str]:
        return write(body, "bad")

    with pytest.raises(ValueError):
        await mutate(store, key, bad)
    after = await store.read(key)
    assert after is not None and (after.rev, after.body) == (doc.rev, {"n": 0})


@pytest.mark.parametrize(
    ("body", "path"),
    [({1: "a"}, "$[1]"), ({"m": {2: "b"}}, "$.m[2]")],
)
async def test_a_non_string_object_key_is_refused_on_revive(
    store: ControlStore, body: dict[str, Any], path: str
) -> None:
    key = _key()
    assert await store.create(key, {"n": 0}) == 1
    doc = await store.read(key)
    assert doc is not None
    assert await store.delete_if(key, doc.rev, doc.gen) is True
    assert await store.read(key) is None

    with pytest.raises(ValueError) as err:
        await store.create(key, body)
    assert path in str(err.value) and "must be a string" in str(err.value)
    assert await store.read(key) is None, "a refused revive wrote"
    assert await store.create(key, {"n": 1}) == doc.rev + 2
    got = await store.read(key)
    assert got is not None and got.body == {"n": 1}


async def test_a_body_with_stringified_numeric_keys_reads_and_a_same_write_is_a_no_op(
    store: ControlStore,
) -> None:
    key = _key()
    body = {"1": "a", "true": "b", "null": "c", "1.5": "d", "nested": {"2": [1, 2]}}
    assert await store.create(key, body) == 1
    got = await store.read(key)
    assert got is not None and got.body == body

    async def same(_cur: Versioned | None) -> Change[str]:
        return write(got.body, "same")

    assert (await mutate(store, key, same)).rev == 1

    async def leave(_cur: Versioned | None) -> Change[str]:
        return keep("keep")

    assert (await mutate(store, key, leave)).rev == 1
    now = await store.read(key)
    assert now is not None and (now.rev, now.body) == (1, body)


async def test_a_string_keyed_body_round_trips_unchanged(store: ControlStore) -> None:
    key = _key()
    body = {"a": {"b-c": [1, 2.5, "x", None, True, {"d": []}]}}
    assert await store.create(key, body) == 1
    got = await store.read(key)
    assert got is not None and got.body == body


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), 1e309])
async def test_a_non_finite_number_is_refused_with_the_validators_own_message(
    store: ControlStore, value: float
) -> None:
    key = _key()
    with pytest.raises(ValueError) as err:
        await store.create(key, {"n": value})
    assert "control-state body number at $.n is not finite" in str(err.value)
    assert "invalid literal" not in str(err.value)
    assert await store.read(key) is None


async def test_a_tombstone_body_is_refused_as_a_feature_body(store: ControlStore) -> None:
    key = _key()
    with pytest.raises(ValueError):
        await store.create(key, dict(TOMBSTONE_BODY))
    assert await store.read(key) is None
    assert await store.create(key, {"n": 0}) == 1
    doc = await store.read(key)
    assert doc is not None

    with pytest.raises(ValueError):
        await store.cas(key, doc.rev, doc.gen, dict(TOMBSTONE_BODY))

    async def tombstone(cur: Versioned | None) -> Change[str]:
        return write(dict(TOMBSTONE_BODY), "x")

    with pytest.raises(ValueError):
        await mutate(store, key, tombstone)
    now = await store.read(key)
    assert now is not None and now.rev == doc.rev and now.body == {"n": 0}


async def test_a_crafted_non_boolean_tombstone_flag_remains_live(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"__tombstone__": 1}) == 1
    got = await store.read(key)
    assert got is not None and got.body == {"__tombstone__": 1}
    assert [v.key for v in await store.read_prefix(key)] == [key]


async def test_a_json_type_change_is_a_real_write(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"flag": 1})
    for new, expected_rev in ((True, 2), (1.0, 3)):

        async def retype(cur: Versioned | None, new: Any = new) -> Change[str]:
            assert cur is not None
            return write({"flag": new}, "changed")

        done = await mutate(store, key, retype)
        assert (done.result, done.rev) == ("changed", expected_rev)
    got = await store.read(key)
    assert got is not None and got.rev == 3 and got.body == {"flag": 1.0}
    assert isinstance(got.body["flag"], float)


async def test_mutate_reports_the_revive_revision(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"n": 0})
    first = await store.read(key)
    assert first is not None
    assert await store.delete_if(key, first.rev, first.gen) is True
    tomb_rev = first.rev + 1

    async def revive(cur: Versioned | None) -> Change[str]:
        assert cur is None
        return write({"n": 1}, "revived")

    done = await mutate(store, key, revive)
    assert (done.result, done.rev) == ("revived", tomb_rev + 1)
    got = await store.read(key)
    assert got is not None and got.rev == tomb_rev + 1 and got.body == {"n": 1}


async def test_create_returns_the_revision_it_wrote(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"n": 0}) == 1
    assert await store.create(key, {"n": 0}) is False
    first = await store.read(key)
    assert first is not None and first.rev == 1
    assert await store.delete_if(key, first.rev, first.gen) is True
    assert await store.create(key, {"n": 1}) == first.rev + 2


async def test_a_body_with_large_integers_round_trips_unchanged(store: ControlStore) -> None:
    for value in (
        2**63,
        2**63 + 1,
        -(2**63) - 1,
        2**64,
        10**30,
        10**100,
        2**200 + 12345,
        10**1000,
    ):
        key = _key()
        assert await store.create(key, {"n": value}) == 1
        for _ in range(2):

            async def same(cur: Versioned | None, value: Any = value) -> Change[str]:
                return write({"n": value}, "same")

            await mutate(store, key, same)
        got = await store.read(key)
        assert got is not None and got.rev == 1
        assert type(got.body["n"]) is int and got.body["n"] == value


async def test_a_body_with_unicode_and_escaped_keys_round_trips_unchanged(
    store: ControlStore,
) -> None:
    import json

    body = {
        "café": "naïve",
        "ключ": "значение",
        "键": "值",
        "emoji😀": "😀é",
        r"\u00e9": "literal-backslash-u",
        'quote"key': 'value"quote',
        "line\nbreak": "a\nb",
        "tab\tkey": "a\tb",
        "ctrl\u0001key": "x\u0001y",
        "é": "combining-e\u0301",
    }
    key = _key()
    assert await store.create(key, body) == 1
    for _ in range(2):

        async def same(cur: Versioned | None) -> Change[str]:
            return write(dict(body), "same")

        await mutate(store, key, same)
    got = await store.read(key)
    assert got is not None and got.rev == 1 and got.body == body
    assert r"\u00e9" in got.body and "é" in got.body
    assert got.body[r"\u00e9"] != got.body["é"]

    key2 = _key()
    assert await store.create(key2, json.loads('{"\\u00e9": "escaped", "a": 1}')) == 1

    async def literal(cur: Versioned | None) -> Change[str]:
        return write({"é": "escaped", "a": 1}, "same")

    await mutate(store, key2, literal)
    got2 = await store.read(key2)
    assert got2 is not None and got2.rev == 1 and got2.body == {"é": "escaped", "a": 1}


async def test_a_body_whose_keys_jsonb_reorders_is_a_no_op_on_a_same_decision(
    store: ControlStore,
) -> None:
    key = _key()
    body = {"zz": 1, "a": 2, "aa": 3, "b": 4, "m": {"zz": 1, "a": 2}}
    assert await store.create(key, body) == 1
    for candidate in (
        {"m": {"a": 2, "zz": 1}, "b": 4, "aa": 3, "a": 2, "zz": 1},
        {"a": 2, "b": 4, "m": {"a": 2, "zz": 1}, "aa": 3, "zz": 1},
    ):

        async def same(cur: Versioned | None, candidate: Any = candidate) -> Change[str]:
            return write(candidate, "same")

        await mutate(store, key, same)
        got = await store.read(key)
        assert got is not None and got.rev == 1 and got.body == body

    key2 = _key()
    first = {"zz": 1, "a": 2, "aa": 3}
    second = {"aa": 3, "zz": 1, "a": 2}
    for expected, candidate in ((first, first), (first, second)):

        async def decide(cur: Versioned | None, b: Any = candidate) -> Change[str]:
            return write(b, "same")

        await mutate(store, key2, decide)
        got = await store.read(key2)
        assert got is not None and got.rev == 1 and got.body == expected


async def test_a_dict_or_list_subclass_body_is_canonicalized(store: ControlStore) -> None:
    import math

    class SubDict(dict):
        pass

    class SubList(list):
        pass

    key = _key()
    assert await store.create(key, SubDict({"n": 1e20, "z": SubDict({"q": -0.0})})) == 1
    for _ in range(2):

        async def same(cur: Versioned | None) -> Change[str]:
            return write(SubDict({"z": SubDict({"q": -0.0}), "n": 1e20}), "same")

        await mutate(store, key, same)
    got = await store.read(key)
    assert got is not None and got.rev == 1
    assert type(got.body["n"]) is int and got.body["n"] == 10**20
    q = got.body["z"]["q"]
    assert type(q) is float and q == 0.0 and math.copysign(1.0, q) > 0

    key2 = _key()
    assert await store.create(key2, {"xs": SubList([1e20, -0.0, 1])}) == 1
    for _ in range(2):

        async def same_list(cur: Versioned | None) -> Change[str]:
            return write({"xs": SubList([1e20, -0.0, 1])}, "same")

        await mutate(store, key2, same_list)
    got2 = await store.read(key2)
    assert got2 is not None and got2.rev == 1
    xs = got2.body["xs"]
    assert type(xs[0]) is int and xs[0] == 10**20
    assert type(xs[1]) is float and xs[1] == 0.0 and math.copysign(1.0, xs[1]) > 0
    assert type(xs[2]) is int and xs[2] == 1

    key3 = _key()
    with pytest.raises(ValueError) as err:
        await store.create(key3, {"m": SubDict({1: "a"})})
    assert "key at $.m[1] must be a string" in str(err.value)
    assert await store.read(key3) is None


async def test_a_non_dict_mapping_or_tuple_body_is_refused_with_its_path(
    store: ControlStore,
) -> None:
    from collections import UserDict

    key = _key()
    with pytest.raises(TypeError) as err:
        await store.create(key, {"m": UserDict({"a": 1})})
    assert "not a JSON body value at $.m: UserDict" in str(err.value)
    assert await store.read(key) is None

    key2 = _key()
    with pytest.raises(TypeError) as err:
        await store.create(key2, {"xs": (1, 2)})
    assert "not a JSON body value at $.xs: tuple" in str(err.value)
    assert await store.read(key2) is None
    assert await store.create(key2, {"ok": 1}) == 1

    async def bad(cur: Versioned | None) -> Change[str]:
        return write({"xs": (1, 2)}, "bad")

    with pytest.raises(TypeError):
        await mutate(store, key2, bad)
    got = await store.read(key2)
    assert got is not None and got.rev == 1 and got.body == {"ok": 1}


async def test_true_one_and_one_float_are_distinct_writes_in_the_body_compare(
    store: ControlStore,
) -> None:
    key = _key()
    assert await store.create(key, {"v": True}) == 1
    steps = (
        ({"v": True}, 1),
        ({"v": 1}, 2),
        ({"v": 1}, 2),
        ({"v": 1.0}, 3),
        ({"v": 1.0}, 3),
        ({"v": True}, 4),
        ({"v": 0}, 5),
        ({"v": 0}, 5),
        ({"v": False}, 6),
        ({"v": 0.0}, 7),
        ({"v": False}, 8),
    )
    for body, expected_rev in steps:

        async def step(cur: Versioned | None, b: Any = body) -> Change[str]:
            return write(b, "step")

        done = await mutate(store, key, step)
        got = await store.read(key)
        assert got is not None and got.rev == expected_rev and done.rev == expected_rev
        assert type(got.body["v"]) is type(body["v"]) and got.body == body


@pytest.mark.parametrize("body", [{"v": "a\u0000b"}, {"a\u0000b": 1}], ids=["value", "key"])
async def test_a_string_with_a_nul_is_refused_before_the_write_on_every_backend(
    store: ControlStore, body: dict[str, Any]
) -> None:
    """Review 4984229987: KeeperMap would store it and Postgres refuses it (22P05)."""
    key = _key()
    with pytest.raises(ValueError, match="NUL"):
        await store.create(key, body)
    assert await store.read(key) is None


_UNENCODABLE = [
    ("value", {"v": "\ud800"}),
    ("key", {"\udc00": 1}),
    ("nested", {"m": {"xs": [{"k": "x\udbff"}]}}),
    ("colliding_pair", {chr(0x10000): 1, "\ud800\udc00": 2}),
]


@pytest.mark.parametrize(("name", "body"), _UNENCODABLE, ids=[n for n, _ in _UNENCODABLE])
async def test_a_lone_surrogate_is_refused_before_the_write_on_every_backend(
    store: ControlStore, name: str, body: dict[str, Any]
) -> None:
    """Reviews 4986729953 and 4986739532: no UTF-8 encoding, so Postgres refuses it (22000)
    and KeeperMap would store an escape that another key's escape equals."""
    key = _key()
    with pytest.raises(ValueError, match="surrogate"):
        await store.create(key, body)
    assert await store.read(key) is None


async def test_astral_text_round_trips_on_every_backend(store: ControlStore) -> None:
    key = _key()
    body = {chr(0x10000): 1, "\U0001f600": ["\U0001f600", chr(0x10FFFF)]}
    assert await store.create(key, body) == 1
    got = await store.read(key)
    assert got is not None and got.body == body


async def test_a_lost_insert_answer_cannot_revive_a_key_other_writers_deleted_twice() -> None:
    """Review 4986729947 on a real Keeper: the insert lands at revision 1, a second writer
    deletes (2), revives (3) and deletes (4), then the first call's answer is lost. The
    create reads back a tombstone of another incarnation and revives nothing: the key stays
    deleted at revision 4 and `mutate` decides again from there with one revive."""
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        real = KeeperControlState()
        key = _key()

        class _LosesTheAnswer:
            """The real client; the first insert lands, others act, its answer is lost."""

            def __init__(self) -> None:
                self.lost = False

            def __getattr__(self, name: str) -> Any:
                return getattr(client, name)

            async def execute(self, sql: str, params: dict[str, Any] | None = None) -> Any:
                await client.execute(sql, params=params)
                if not self.lost and sql.lstrip().upper().startswith("INSERT"):
                    self.lost = True
                    first = await real.read(key)
                    assert first is not None and first.rev == 1
                    assert await real.delete_if(key, 1, first.gen)  # 2
                    await mutate(real, key, _revive_with({"n": "b"}))  # 3
                    second = await real.read(key)
                    assert second is not None and second.rev == 3 and second.gen != first.gen
                    assert await real.delete_if(key, 3, second.gen)  # 4
                    raise ConnectionError("the answer was lost")

        flaky = KeeperControlState(_LosesTheAnswer())
        assert await flaky.create(key, {"n": "a"}) is False
        assert await real.read(key) is None, "the lost-answer create revived the deleted key"
        raw = await real._read_raw(key)
        assert raw is not None and raw.rev == 4

        done = await mutate(real, key, _revive_with({"n": "a"}))
        assert done.rev == 5
        got = await real.read(key)
        assert got is not None and got.rev == 5 and got.body == {"n": "a"}
    finally:
        await client.disconnect()


def _revive_with(body: dict[str, Any]) -> Any:
    async def decide(cur: Versioned | None) -> Change[str]:
        return write(body, "w") if cur is None else keep("w")

    return decide
