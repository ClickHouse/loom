"""R37 live: a fenced write follows no redirect (301, 302, 303, and a 307 or 308 whose Location
lost the query) and fails as not done (4988411463, 4988419112, 4988821050); a key the two stores treat differently is refused alike before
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

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, key: str, status: int, bare: bool = False
    ) -> None:
        self.status = status
        self.bare = bare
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
        elif self.bare:
            where = "/second"  # a 307 or 308 whose Location lost the query that holds the statement
        return web.Response(status=self.status, headers={"Location": where})

    async def _root(self, request: web.Request) -> web.Response:
        self.root.append(request.method)  # what a followed 301, 302 or 303 reaches
        return web.Response(status=200, text="Ok.\n")

    async def _second(self, request: web.Request) -> web.Response:
        self.second.append(request.method)
        if not request.rel_url.raw_query_string:  # no statement came: the server root answers 200
            await request.read()
            return web.Response(status=200, text="Ok.\n")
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


_REDIRECTS = [
    (301, False),
    (302, False),
    (303, False),
    (307, True),
    (307, False),
    (308, True),
    (308, False),
]


@pytest.mark.parametrize("size", [10, 200_000], ids=["small", "200000-chars"])
@pytest.mark.parametrize("what", ["create", "cas"])
@pytest.mark.parametrize(
    ("status", "bare"), _REDIRECTS, ids=[f"{s}-{'bare' if b else 'full'}" for s, b in _REDIRECTS]
)
async def test_a_fenced_write_follows_no_redirect_and_fails_as_not_done(
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    bare: bool,
    what: str,
    size: int,
) -> None:
    """A 301, 302 or 303 turns the write into a GET; a 307 or 308 whose Location lost the query
    keeps the POST and the file part of a document and loses the statement. Neither is followed:
    `create` does not answer a revision for a row nobody wrote, and the target is never reached."""
    client = await _connected(ch_client)
    try:
        state = KeeperControlState()
        key = _key()
        before = {"n": "a"}
        if what == "cas":
            assert await state.create(key, before) == 1
        doc = {"x": "a" * size}

        async def decide(cur: Any) -> Change[str]:
            return write(doc, "w") if cur is None or what == "cas" else keep("w")

        async with _Hop(monkeypatch, key, status, bare) as hop:
            try:
                done = await mutate(state, key, decide)
            except BackendUnavailableError as e:
                assert f"HTTP {status}" in str(e) and "not done" in str(e)
            else:
                got = await state.read(key)
                pytest.fail(f"mutate reported revision {done.rev}, read(key) is {got}")
            assert hop.second == hop.root == [], "the redirect was followed"
        got = await state.read(key)
        assert got is None if what == "create" else (got is not None and got.body == before)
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
