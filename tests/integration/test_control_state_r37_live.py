"""R37 live: a key the two stores treat differently is refused alike before either is reached
(4988411465); a document past ClickHouse's 128 KiB form field limit is written whole on both
stores (4988427136, 4988545859)."""

# ruff: noqa: F811
from __future__ import annotations

from typing import Any

import pytest

from server.core import control_state as cs
from server.core.control_state import ControlStore
from tests.integration.test_control_state_live_ch import _key, store  # noqa: F401

pytestmark = pytest.mark.asyncio


async def _connected(ch_client: Any) -> Any:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    return client


_NUL = "cs:before\x00after"
_SURROGATE = "cs:a" + chr(0xD800) + "b"
_LONG = "cs:" + "k" * cs.MAX_KEY_BYTES


@pytest.mark.parametrize("key", [_NUL, _SURROGATE, _LONG], ids=["nul", "surrogate", "long"])
async def test_a_key_one_store_would_refuse_is_refused_alike_by_both(
    store: ControlStore, key: str
) -> None:
    kind = type(store).__name__
    for name, call in {
        "create": lambda: store.create(key, {"n": 1}),
        "read": lambda: store.read(key),
        "read_prefix": lambda: store.read_prefix(key),
        "cas": lambda: store.cas(key, 1, "g", {"n": 1}),
        "delete_if": lambda: store.delete_if(key, 1, "g"),
    }.items():
        with pytest.raises(ValueError, match=r"^a control-state key (holds|is longer)") as err:
            await call()
        print(f"R37 {kind} {name}: {err.value}")
    assert key.encode("utf-8", "surrogatepass")  # the key itself is the same on both


async def test_a_key_both_stores_take_is_taken_by_both(store: ControlStore) -> None:
    for key in ("cs:ctl\x01\n" + _key(), "a/b/../c" + _key(), "é" * 100 + _key()):
        assert await store.create(key, {"n": 1}) == 1
        got = await store.read(key)
        assert got is not None and got.key == key
        assert [v.key for v in await store.read_prefix(key)] == [key]


_SIZES = {
    "134000-ascii": {"x": "a" * 134_000},
    "15000-emoji": {"x": "\U0001f600" * 15_000},
    "at-the-bound": {"x": "a" * (cs.DOC_INLINE_BYTES - 8)},
    "past-the-bound": {"x": "a" * (cs.DOC_INLINE_BYTES - 7)},
    "5-mb": {"x": "a" * 5_000_000},
}


@pytest.mark.parametrize("name", list(_SIZES))
async def test_a_document_of_any_size_is_written_whole_on_both_stores(
    store: ControlStore, name: str
) -> None:
    body = _SIZES[name]
    key = _key()
    assert await store.create(key, body) == 1
    first = await store.read(key)
    assert first is not None and first.body == body
    other = {"y": body["x"][:-1] + "b"}
    assert await store.cas(key, 1, first.gen, other) is True
    second = await store.read(key)
    assert second is not None and second.rev == 2 and second.body == other
    assert await store.cas(key, 2, first.gen, body) is True  # back, as a larger document
    assert await store.delete_if(key, 3, first.gen) is True
    assert await store.create(key, other) == 5  # revived: the tombstone's revision + 1
    third = await store.read(key)
    assert third is not None and third.body == other and third.gen != first.gen
