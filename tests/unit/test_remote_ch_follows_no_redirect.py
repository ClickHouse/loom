"""A client of another ClickHouse sends each request to the address it was built for. A
redirect is an answer with its status, which fails the statement as any status without a
ClickHouse code does, and no request goes to the address it names: at start-up, for a
statement, an insert, a streamed read and a ping, and on a session the driver opens later.
A plain connection to a vetted address reaches it through no proxy the environment names,
and a connection by name goes through the one the environment names. The blocking client
an absorb's source and a deployment move's stores take holds to the same."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import clickhouse_connect
import pytest
from aiohttp import web
from clickhouse_connect.driver import httputil
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

from server.core.ch import ExternalCHClient
from server.core.remote_ch import blocking_client, connect, driver_client, failure

_REDIRECTS = (301, 302, 303, 307, 308)
# Where the `Location` of a redirect points: the second server, the answering server's
# own address with another path, and a path alone.
_LOCATIONS = ("another host", "the same host", "a relative path")
_EVERY_REDIRECT = pytest.mark.parametrize(
    ("status", "to"), [(status, to) for status in _REDIRECTS for to in _LOCATIONS]
)
# The registered name: a client pinned to an address never looks it up.
_HOST = "db.example.test"
_PASSWORD = "made-up-password"
# One request as a server got it: its method, its path, whether it carried an
# `Authorization` header, and its body.
_Got = tuple[str, str, bool, bytes]


@dataclass
class _Stage:
    """Two servers on loopback ports. `first` stands for the registered host: it answers
    as a ClickHouse does at start-up until `redirecting` is set, and from then on every
    request with `status` and a `Location` that points where `to` says. `second` stands
    for the address a redirect names and answers 200. Each keeps what reached it."""

    status: int
    to: str
    redirecting: bool
    first: int = 0
    second: int = 0
    at_first: list[_Got] = field(default_factory=list)
    at_second: list[_Got] = field(default_factory=list)

    def location(self) -> str:
        return {
            "another host": f"http://127.0.0.1:{self.second}/elsewhere",
            "the same host": f"http://127.0.0.1:{self.first}/elsewhere",
            "a relative path": "/elsewhere",
        }[self.to]

    def followed(self) -> list[_Got]:
        """The requests a followed redirect sent: each that reached the second server,
        and each for the path a `Location` adds at the first."""
        return self.at_second + [got for got in self.at_first if got[1] == "/elsewhere"]


async def _got(request: web.Request) -> _Got:
    return request.method, request.path, "Authorization" in request.headers, await request.read()


@asynccontextmanager
async def _listening(answer: Callable[[_Got], web.Response]) -> AsyncIterator[int]:
    """A server on a loopback port the system picks, closed on exit: its port."""

    async def handle(request: web.Request) -> web.Response:
        return answer(await _got(request))

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        yield runner.addresses[0][1]
    finally:
        await runner.cleanup()


@asynccontextmanager
async def _stage(status: int, to: str, *, redirecting: bool = False) -> AsyncIterator[_Stage]:
    stage = _Stage(status, to, redirecting)

    def first(got: _Got) -> web.Response:
        stage.at_first.append(got)
        if stage.redirecting and got[1] != "/elsewhere":
            return web.Response(status=stage.status, headers={"Location": stage.location()})
        # The driver reads the version and the time zone first; an empty answer is a
        # statement with no rows.
        if got[3].startswith(b"SELECT version(), timezone()"):
            return web.Response(text="25.1.1.1\tUTC\n")
        return web.Response()

    def second(got: _Got) -> web.Response:
        stage.at_second.append(got)
        return web.Response()

    async with _listening(first) as stage.first, _listening(second) as stage.second:
        yield stage


async def _connect(stage: _Stage, *, address: str = "127.0.0.1") -> Any:
    """A client of the first server, built as a live source's is: pinned to the vetted
    address, plain on loopback, sending no `readonly`. With no `address` it connects by
    name."""
    return await connect(
        _HOST,
        address=address,
        port=stage.first,
        secure=False,
        database="default",
        user="reader",
        password=_PASSWORD,
        client_name="loom-test",
        send_receive_timeout=30,
        readonly=None,
    )


@asynccontextmanager
async def _client(stage: _Stage) -> AsyncIterator[Any]:
    client = await _connect(stage)
    try:
        yield client
    finally:
        await client.close()


async def _error(sent: Awaitable[Any]) -> BaseException | None:
    """What `sent` raised, None when it was answered."""
    try:
        await sent
    except Exception as e:  # noqa: BLE001 — the case asserts on the class
        return e
    return None


def _statement(client: Any) -> Awaitable[Any]:
    """The statement a live source's login sends."""
    return client.raw_query("SELECT version() AS v", fmt="JSONEachRow")


@_EVERY_REDIRECT
async def test_a_redirect_at_start_up_is_not_followed(status: int, to: str) -> None:
    async with _stage(status, to, redirecting=True) as stage:
        with pytest.raises(DatabaseError) as refused:
            await _connect(stage)
    assert stage.followed() == []
    # The first statement reached the vetted address once, with the credential.
    assert [got[:3] for got in stage.at_first] == [("POST", "/", True)]
    # A caller reads it as it reads any status that is not ClickHouse's own.
    assert failure(refused.value) is None


@_EVERY_REDIRECT
async def test_a_redirected_statement_is_not_followed(status: int, to: str) -> None:
    async with _stage(status, to) as stage, _client(stage) as client:
        stage.redirecting = True
        error = await _error(_statement(client))
        reached = await client.ping()
    assert stage.followed() == []
    assert isinstance(error, DatabaseError) and failure(error) is None
    assert reached is False


@pytest.mark.parametrize("status", _REDIRECTS)
async def test_a_redirected_insert_and_a_redirected_stream_are_not_followed(status: int) -> None:
    async with _stage(status, "another host") as stage, _client(stage) as client:
        stage.redirecting = True
        inserted = await _error(client.raw_insert("t", insert_block=b"1\n", fmt="TabSeparated"))
        streamed = await _error(client.raw_stream("SELECT 1", fmt="TabSeparated"))
    assert stage.followed() == []
    assert isinstance(inserted, DatabaseError) and failure(inserted) is None
    assert isinstance(streamed, DatabaseError) and failure(streamed) is None
    # Both reached the vetted address, the insert with its rows.
    assert stage.at_first[-2][3].endswith(b"1\n")


@_EVERY_REDIRECT
async def test_a_session_the_driver_opens_later_follows_no_redirect(status: int, to: str) -> None:
    async with _stage(status, to) as stage, _client(stage) as client:
        opened_first = client._session
        # What the driver also does by itself once its connections reach their age.
        await client.close_connections()
        assert client._session is not opened_first
        stage.redirecting = True
        error = await _error(_statement(client))
    assert stage.followed() == []
    assert isinstance(error, DatabaseError) and failure(error) is None


@pytest.mark.parametrize("status", _REDIRECTS)
async def test_a_record_database_client_follows_no_redirect(status: int) -> None:
    async with _stage(status, "another host", redirecting=True) as stage:
        record = ExternalCHClient(
            host=_HOST,
            address="127.0.0.1",
            port=stage.first,
            secure=False,
            database="record",
            username="writer",
            password=_PASSWORD,
        )
        with pytest.raises(DatabaseError):
            await record.connect()
    assert stage.followed() == []
    assert [got[:3] for got in stage.at_first] == [("POST", "/", True)]


async def test_a_plain_connection_to_a_vetted_address_goes_through_no_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def read(stage: _Stage) -> None:
        async with _client(stage) as client:
            await _statement(client)

    async with _stage(307, "another host") as stage:
        # The second server stands for the proxy: a client that used it would send it
        # every request, credential included.
        for name in ("http_proxy", "no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{stage.second}")
        error = await _error(read(stage))
    assert stage.at_second == []
    assert error is None
    assert stage.at_first[-1][:3] == ("POST", "/", True)
    assert b"SELECT version() AS v" in stage.at_first[-1][3]


async def test_a_connection_by_name_goes_through_the_proxy_the_environment_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _stage(307, "another host") as stage:
        # The second server stands for the proxy, which answers no ClickHouse start-up
        # statement: what the case reads is where the first request went.
        for name in ("http_proxy", "no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{stage.second}")
        await _error(_connect(stage, address=""))
    assert stage.at_first == []
    assert stage.at_second and stage.at_second[0][0] == "POST"


def _configured(client: Any) -> dict[str, dict[str, Any]]:
    """What a client was built with: each plain attribute of it and of its backend, but
    for the moment the backend last replaced its connections."""

    def plain(held: Any) -> dict[str, Any]:
        return {
            name: value
            for name, value in vars(held).items()
            if isinstance(value, str | int | float | bool | type(None) | dict)
            and name != "_last_pool_reset"
        }

    return {"client": plain(client), "backend": plain(client._backend)}


async def test_the_constructor_builds_the_client_the_drivers_factory_builds() -> None:
    """For the keywords `connect` passes on a plain connection: a release of the driver
    whose factory sets a default the constructor does not is seen here."""
    async with _stage(307, "another host") as stage:
        arguments: dict[str, Any] = {
            "host": "127.0.0.1",
            "port": stage.first,
            "username": "reader",
            "password": _PASSWORD,
            "database": "default",
            "secure": False,
            "connect_timeout": 5,
            "send_receive_timeout": 30,
            "compress": True,
            "client_name": "loom-test",
            "settings": {},
            "autogenerate_session_id": False,
        }
        from_factory = await clickhouse_connect.get_async_client(**arguments)
        try:
            ours = await driver_client(**arguments)
            try:
                held, made = _configured(ours), _configured(from_factory)
                assert [
                    (part, name)
                    for part in held
                    for name in sorted(held[part].keys() | made[part].keys())
                    if held[part].get(name, ...) != made[part].get(name, ...)
                ] == []
            finally:
                await ours.close()
        finally:
            await from_factory.close()


def _blocking(port: int, **arguments: Any) -> Any:
    """A blocking client of the server on `port`, built as an absorb's source is: by name,
    plain."""
    return blocking_client(
        host="127.0.0.1",
        port=port,
        secure=False,
        username="reader",
        password=_PASSWORD,
        database="default",
        compress=True,
        connect_timeout=5,
        send_receive_timeout=30,
        settings={"session_timezone": "UTC"},
        **arguments,
    )


def _blocking_error(sent: Callable[[], Any]) -> BaseException | None:
    try:
        sent()
    except Exception as e:  # noqa: BLE001 — the case asserts on the class
        return e
    return None


@_EVERY_REDIRECT
async def test_a_blocking_client_follows_no_redirect_at_start_up(status: int, to: str) -> None:
    async with _stage(status, to, redirecting=True) as stage:
        error = await asyncio.to_thread(_blocking_error, lambda: _blocking(stage.first))
    assert stage.followed() == []
    assert isinstance(error, DatabaseError) and failure(error) is None
    assert [got[:3] for got in stage.at_first] == [("POST", "/", True)]


@_EVERY_REDIRECT
async def test_a_blocking_client_follows_no_redirect_for_a_statement_an_insert_or_a_stream(
    status: int, to: str
) -> None:
    async with _stage(status, to) as stage:
        client = await asyncio.to_thread(_blocking, stage.first)
        try:
            stage.redirecting = True

            def sent() -> list[BaseException | None]:
                return [
                    _blocking_error(lambda: client.raw_query("SELECT 1", fmt="TabSeparated")),
                    _blocking_error(
                        lambda: client.raw_insert("t", insert_block=b"1\n", fmt="TabSeparated")
                    ),
                    _blocking_error(lambda: client.raw_stream("SELECT 1", fmt="TabSeparated")),
                ]

            errors = await asyncio.to_thread(sent)
        finally:
            await asyncio.to_thread(client.close)
    assert stage.followed() == []
    assert all(isinstance(e, DatabaseError) and failure(e) is None for e in errors), errors


async def test_a_blocking_client_by_name_goes_through_the_proxy_the_environment_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _stage(307, "another host") as stage:
        for name in ("http_proxy", "no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{stage.second}")
        await asyncio.to_thread(_blocking_error, lambda: _blocking(stage.first))
    assert stage.at_first == []
    assert stage.at_second and stage.at_second[0][0] == "POST"


_PROXY_VARIABLES = (
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


@pytest.mark.parametrize(
    ("secure", "env", "asked"),
    [
        (True, {"HTTPS_PROXY": "http://tls-proxy:3128"}, {"https_proxy": "http://tls-proxy:3128"}),
        (True, {"HTTP_PROXY": "http://plain-proxy:3128"}, {"https_proxy": None}),
        (
            False,
            {"HTTP_PROXY": "http://plain-proxy:3128"},
            {"http_proxy": "http://plain-proxy:3128"},
        ),
        (False, {"ALL_PROXY": "http://any-proxy:3128"}, {"http_proxy": None}),
    ],
)
def test_a_blocking_client_takes_the_proxy_the_async_client_takes(
    monkeypatch: pytest.MonkeyPatch, secure: bool, env: dict[str, str], asked: dict[str, Any]
) -> None:
    """`HTTPS_PROXY` alone over TLS, `HTTP_PROXY` alone on a plain connection, never
    `ALL_PROXY`. The driver's own blocking factory would also take `HTTP_PROXY` over TLS."""
    for name in _PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    pools: list[tuple[dict[str, Any], Any]] = []
    build = httputil.get_pool_manager

    def pool_manager(**keywords: Any) -> Any:
        pools.append((keywords, build(**keywords)))
        return pools[-1][1]

    monkeypatch.setattr(httputil, "get_pool_manager", pool_manager)
    monkeypatch.setattr(clickhouse_connect, "get_client", lambda **kw: _Built())
    try:
        blocking_client(host="ch.example.com", port=8443 if secure else 8123, secure=secure)
        assert [keywords for keywords, _ in pools] == [asked]
    finally:
        for _, pool in pools:
            httputil._close_pool_manager(pool)


class _Built:
    """What the driver's factory answers, without a server."""

    def __init__(self) -> None:
        self._backend = type("Backend", (), {})()


def test_a_blocking_client_that_cannot_start_leaves_no_pool_open() -> None:
    """A start that fails closes the client's pool: cleared and out of the driver's list of
    pools, which it otherwise keeps for good."""
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        port = held.getsockname()[1]
    before = set(httputil.all_managers)
    with pytest.raises(OperationalError):
        _blocking(port)
    assert set(httputil.all_managers) == before


def test_a_pool_that_fails_to_close_leaves_the_starts_error_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(**keywords: Any) -> Any:
        raise OperationalError("the server refused the connection")

    def stuck(pool: Any) -> None:
        raise OSError("the pool could not close")

    close = httputil._close_pool_manager
    build = httputil.get_pool_manager
    pools: list[Any] = []
    monkeypatch.setattr(
        httputil, "get_pool_manager", lambda **kw: pools.append(build(**kw)) or pools[-1]
    )
    monkeypatch.setattr(clickhouse_connect, "get_client", refused)
    monkeypatch.setattr(httputil, "_close_pool_manager", stuck)
    try:
        with pytest.raises(OperationalError, match="refused the connection"):
            _blocking(1)
    finally:
        for pool in pools:
            close(pool)


def test_a_blocking_client_refuses_the_keywords_that_shape_the_drivers_pool() -> None:
    """With a pool passed in, the driver applies none of them: a caller would get a client
    without the TLS check or the proxy it asked for."""
    for keyword, value in (("verify", False), ("ca_cert", "certifi"), ("http_proxy", "p")):
        with pytest.raises(TypeError, match=keyword):
            _blocking(1, **{keyword: value})


async def test_a_blocking_client_closes_its_pool_and_is_built_as_the_factory_builds() -> None:
    """For the keywords `move_ch.server_endpoint` passes on a plain connection, but the
    pool: the driver's factory shares one it does not close, and this client's is its own,
    closed with it. A release of the driver whose factory sets a default the constructor
    does not, or whose client no longer closes a pool it is told it owns, is seen here."""
    async with _stage(307, "another host") as stage:
        ours = await asyncio.to_thread(_blocking, stage.first)
        made = await asyncio.to_thread(
            clickhouse_connect.get_client,
            host="127.0.0.1",
            port=stage.first,
            secure=False,
            username="reader",
            password=_PASSWORD,
            database="default",
            compress=True,
            connect_timeout=5,
            send_receive_timeout=30,
            settings={"session_timezone": "UTC"},
        )
        try:
            # Each client draws a session id of its own.
            held, built = (
                {
                    part: {
                        name: {k: v for k, v in value.items() if k != "session_id"}
                        if isinstance(value, dict)
                        else value
                        for name, value in attributes.items()
                    }
                    for part, attributes in _configured(client).items()
                }
                for client in (ours, made)
            )
            assert [
                (part, name)
                for part in held
                for name in sorted(held[part].keys() | built[part].keys())
                if held[part].get(name, ...) != built[part].get(name, ...)
            ] == [("backend", "owns_pool_manager")]
        finally:
            pool = ours._backend.http
            await asyncio.to_thread(ours.close)
            await asyncio.to_thread(made.close)
    assert pool not in httputil.all_managers
