"""R37 live: a redirect that would repeat a fenced write as a GET fails the write as not done
(4988411463, 4988419112); a key the two stores treat differently is refused alike before
either is reached (4988411465); a document past ClickHouse's 128 KiB form field limit is
written whole on both stores (4988427136, 4988545859)."""

# ruff: noqa: F811
from __future__ import annotations

import re
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from yarl import URL

from server.core import control_state as cs
from server.core.control_state import Change, ControlStore, KeeperControlState, keep, mutate, write
from server.core.errors import BackendUnavailableError
from tests.integration.test_control_state_live_ch import _key, store  # noqa: F401

pytestmark = pytest.mark.asyncio

_WRITE = re.compile(r"\b(INSERT INTO|ALTER TABLE)\b", re.IGNORECASE)


class _Hop:
    """A local HTTP server in front of ClickHouse for one key's write: `/first` answers `status`
    with `Location: /second` for a 307 or 308, and with the server root (no query) for a 301, 302
    or 303. `/second` forwards the POST to ClickHouse as it came (method, query, body); the root
    answers 200 to any method, as ClickHouse's root does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, key: str, status: int) -> None:
        self.status = status
        self.second: list[str] = []
        self.root: list[str] = []
        self._target: tuple[str, dict[str, str]] = ("", {})
        self._original = original = aiohttp.ClientSession.request
        here = self

        async def _request(session: Any, method: str, url: Any, **kw: Any) -> Any:
            body = kw.get("data")
            raw = body.getvalue() if hasattr(body, "getvalue") else b""
            text = str(kw.get("params") or "") + (raw.decode() if raw else "")
            if here._target[0] or key not in text or not _WRITE.search(text):
                return await original(session, method, url, **kw)
            here._target = (str(url), dict(kw.get("headers") or {}))
            return await original(session, method, f"{here.base}/first", **kw)

        monkeypatch.setattr(aiohttp.ClientSession, "request", _request)

    async def __aenter__(self) -> _Hop:
        app = web.Application()
        app.router.add_route("*", "/first", self._first)
        app.router.add_route("*", "/second", self._second)
        app.router.add_route("*", "/", self._root)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.base = f"http://127.0.0.1:{self._runner.addresses[0][1]}"
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self._runner.cleanup()

    async def _first(self, request: web.Request) -> web.Response:
        await request.read()
        where = f"/second?{request.rel_url.raw_query_string}"
        if self.status in (301, 302, 303):
            where = "/"  # the root of the server, without the query
        return web.Response(status=self.status, headers={"Location": where})

    async def _root(self, request: web.Request) -> web.Response:
        self.root.append(request.method)  # what a followed 301, 302 or 303 reaches
        return web.Response(status=200, text="Ok.\n")

    async def _second(self, request: web.Request) -> web.Response:
        self.second.append(request.method)
        url, headers = self._target
        if "Content-Type" in request.headers:  # the multipart boundary of a document's file
            headers = {**headers, "Content-Type": request.headers["Content-Type"]}
        target = URL(f"{url}?{request.rel_url.raw_query_string}", encoded=True)
        async with aiohttp.ClientSession(auto_decompress=False) as s:
            answer = await self._original(
                s, "POST", target, data=await request.read(), headers=headers
            )
            return web.Response(status=answer.status, body=await answer.read())


async def _connected(ch_client: Any) -> Any:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    return client


async def _new(cur: Any) -> Change[str]:
    return write({"n": "a"}, "w") if cur is None else keep("w")


async def _next(cur: Any) -> Change[str]:
    return write({"n": "b"}, "w")


@pytest.mark.parametrize("status", [301, 302, 303])
@pytest.mark.parametrize("what", ["create", "cas"])
async def test_a_redirect_that_turns_a_write_into_a_get_fails_the_write_as_not_done(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, status: int, what: str
) -> None:
    client = await _connected(ch_client)
    try:
        state = KeeperControlState()
        key = _key()
        if what == "cas":
            assert await state.create(key, {"n": "a"}) == 1
        async with _Hop(monkeypatch, key, status) as hop:
            try:
                done = await mutate(state, key, _new if what == "create" else _next)
            except BackendUnavailableError as e:
                assert f"HTTP {status}" in str(e) and "not done" in str(e)
            else:
                got = await state.read(key)
                pytest.fail(f"mutate reported revision {done.rev}, read(key) is {got}")
            assert hop.second == hop.root == [], "the redirect was not followed"
        got = await state.read(key)
        assert got is None if what == "create" else (got is not None and got.rev == 1)
    finally:
        await client.disconnect()


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("what", ["create", "cas"])
async def test_a_redirect_that_repeats_the_method_and_body_is_followed_and_the_write_lands(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, status: int, what: str
) -> None:
    client = await _connected(ch_client)
    try:
        state = KeeperControlState()
        key = _key()
        if what == "cas":
            assert await state.create(key, {"n": "a"}) == 1
        async with _Hop(monkeypatch, key, status) as hop:
            done = await mutate(state, key, _new if what == "create" else _next)
            assert hop.second == ["POST"]
        got = await state.read(key)
        assert got is not None and got.rev == done.rev == (1 if what == "create" else 2)
    finally:
        await client.disconnect()


@pytest.mark.parametrize("status", [302, 307])
async def test_a_document_sent_as_a_table_follows_the_same_rule_with_its_file(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    client = await _connected(ch_client)
    try:
        state = KeeperControlState()
        key = _key()
        body = {"x": "a" * 200_000}
        async with _Hop(monkeypatch, key, status) as hop:
            if status == 307:
                assert await state.create(key, body) == 1
                assert hop.second == ["POST"]
            else:
                with pytest.raises(BackendUnavailableError):
                    await state.create(key, body)
                assert hop.second == hop.root == []
        got = await state.read(key)
        assert (got is not None and got.body == body) if status == 307 else got is None
    finally:
        await client.disconnect()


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
