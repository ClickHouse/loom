"""R32 QA live probes on every backend (Keeper and Postgres): the create state machine's
observable answers, the surrogate refusal on the validator path and the fast path, and
text next to the surrogate block round-tripping."""

# ruff: noqa: F811
from __future__ import annotations

import asyncio
import contextvars
from typing import Any

import pytest

from server.core.control_state import ControlStore, KeeperControlState, keep, mutate, write
from tests.integration.test_control_state_live_ch import _key, store  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_create_over_a_live_key_answers_false_and_leaves_it(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"n": "a"}) == 1
    assert await store.create(key, {"n": "b"}) is False
    got = await store.read(key)
    assert got is not None and got.rev == 1 and got.body == {"n": "a"}


async def test_create_over_a_tombstone_revives_it_once(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"n": "a"}) == 1
    first = await store.read(key)
    assert first is not None
    assert await store.delete_if(key, 1, first.gen)
    assert await store.read(key) is None
    assert await store.create(key, {"n": "b"}) == 3, "delete is rev 2, the revive rev 3"
    got = await store.read(key)
    assert got is not None and got.rev == 3 and got.body == {"n": "b"} and got.gen != first.gen
    assert await store.create(key, {"n": "c"}) is False


async def test_mutate_over_a_tombstone_writes_once(store: ControlStore) -> None:
    key = _key()
    assert await store.create(key, {"n": "a"}) == 1
    first = await store.read(key)
    assert first is not None and await store.delete_if(key, 1, first.gen)

    async def decide(cur: Any) -> Any:
        return write({"n": "b"}, "w") if cur is None else keep("w")

    done = await mutate(store, key, decide)
    assert done.rev == 3


_BAD = [
    ("value", {"v": "\ud800"}),
    ("value_low", {"v": "x\udfffy"}),
    ("key", {"\udc00": 1}),
    ("list", {"xs": [1, "\udbff"]}),
    ("list_of_dicts", {"xs": [{"\ud800": 1}]}),
    ("slow_float_path", {"f": -0.0, "v": "\ud800"}),
    ("slow_big_float_path", {"f": 1e20, "k": {"\udc00": "v"}}),
    ("colliding_pair", {chr(0x10000): 1, "\ud800\udc00": 2}),
]


@pytest.mark.parametrize(("name", "body"), _BAD, ids=[n for n, _ in _BAD])
async def test_a_lone_surrogate_is_refused_by_create_cas_and_mutate(
    store: ControlStore, name: str, body: dict[str, Any]
) -> None:
    key = _key()
    with pytest.raises(ValueError, match="surrogate"):
        await store.create(key, body)
    assert await store.read(key) is None
    assert await store.create(key, {"ok": 1}) == 1
    cur = await store.read(key)
    assert cur is not None
    with pytest.raises(ValueError, match="surrogate"):
        await store.cas(key, cur.rev, cur.gen, body)

    async def decide(_cur: Any) -> Any:
        return write(body, "w")

    with pytest.raises(ValueError, match="surrogate"):
        await mutate(store, _key(), decide)
    after = await store.read(key)
    assert after is not None and after.rev == 1 and after.body == {"ok": 1}


_GOOD = ["\ud7ff", "\ue000", "\uffff", chr(0x10000), chr(0x10FFFF), "\U0001f600", "日本語é"]


@pytest.mark.parametrize("s", _GOOD, ids=[ascii(g) for g in _GOOD])
async def test_text_next_to_the_surrogate_block_round_trips(store: ControlStore, s: str) -> None:
    key = _key()
    body = {s: [s, {"k": s}], "v": s}
    assert await store.create(key, body) == 1
    got = await store.read(key)
    assert got is not None and got.body == body
    # the slow path (a -0.0 goes through the validator) carries it the same way
    key2 = _key()
    slow = {"z": -0.0, s: s}
    assert await store.create(key2, slow) == 1
    got2 = await store.read(key2)
    assert got2 is not None and got2.body == {"z": 0.0, s: s}


async def test_two_distinct_astral_keys_stay_distinct(store: ControlStore) -> None:
    """Valid astral keys that are different characters stay different keys."""
    key = _key()
    body = {chr(0x10000): 1, chr(0x10001): 2}
    assert await store.create(key, body) == 1
    got = await store.read(key)
    assert got is not None and got.body == body


async def test_a_create_whose_http_send_is_resent_by_the_driver_does_not_undo_a_later_delete(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 4987054364, injected at the HTTP session as the reviewer did: the insert lands,
    the connection then drops (`ServerDisconnectedError`), other writers delete, revive and
    delete the key again, and the driver resends the POST on its own (clickhouse-connect 1.9
    does, `query_retries` or not). The create must answer False and leave the key deleted at
    revision 4, whatever the installed driver does."""
    import aiohttp

    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        real = KeeperControlState()
        key = _key()
        state = {"armed": True, "posts": 0}
        original = aiohttp.ClientSession.request

        async def _request(self: Any, method: str, url: Any, **kw: Any) -> Any:
            body = kw.get("data")
            raw = body.getvalue() if hasattr(body, "getvalue") else body
            text = raw.decode() if isinstance(raw, bytes | bytearray) else str(raw or "")
            params = str(kw.get("params") or "")
            is_insert = text.lstrip().upper().startswith("INSERT") and key in text + params
            if not (state["armed"] and is_insert):
                return await original(self, method, url, **kw)
            state["posts"] += 1
            if state["posts"] > 1:
                return await original(self, method, url, **kw)  # the driver's resend
            response = await original(self, method, url, **kw)  # the insert lands
            await response.read()
            response.release()
            state["armed"] = False

            async def others() -> None:
                first = await real.read(key)
                assert first is not None and first.rev == 1
                assert await real.delete_if(key, 1, first.gen)  # 2
                await mutate(real, key, _revive_with({"n": "b"}))  # 3
                second = await real.read(key)
                assert second is not None and second.rev == 3
                assert await real.delete_if(key, 3, second.gen)  # 4

            # Other writers are other processes: they run outside this call's context.
            await asyncio.create_task(others(), context=contextvars.Context())
            state["armed"] = True
            raise aiohttp.ServerDisconnectedError("injected after the insert landed")

        monkeypatch.setattr(aiohttp.ClientSession, "request", _request)
        assert await real.create(key, {"n": "a"}) is False
        monkeypatch.setattr(aiohttp.ClientSession, "request", original)
        assert await real.read(key) is None, "the resent create revived the deleted key"
        raw_row = await real._read_raw(key)
        assert raw_row is not None and raw_row.rev == 4
    finally:
        await client.disconnect()


def _revive_with(body: dict[str, Any]) -> Any:
    from server.core.control_state import Change, Versioned, keep

    async def decide(cur: Versioned | None) -> Change[str]:
        return write(body, "w") if cur is None else keep("w")

    return decide
