"""The driver's text scans cache their answers by text (`server.core.ch._cache_sql_scans`)."""

from __future__ import annotations

import inspect
import sys
import tomllib
from collections.abc import Callable
from contextlib import AbstractContextManager
from importlib.metadata import version
from pathlib import Path
from types import ModuleType
from typing import Any

import clickhouse_connect.driver
import pytest
from clickhouse_connect.driver import _backendclient, asyncclient, binding, client, query
from clickhouse_connect.driver._backend import httpcommon
from clickhouse_connect.driver.binding import bind_query
from clickhouse_connect.driver.query import QueryContext

from server.core import ch, chdb

# The modules of clickhouse-connect 1.14.0 that call each scan by name, other than
# `_backend.httpcommon`, which holds the driver's read-only check.
_HOLDERS: dict[str, tuple[ModuleType, ...]] = {
    "_server_bind_matches": (binding,),
    "_query_is_read_only": (binding, client, asyncclient, _backendclient),
    "_strip_trailing_semicolons": (binding, query, client),
}

_STATEMENTS = (
    "SELECT 1",
    "SELECT key FROM loom.memory WHERE org = {org:String} LIMIT {n:UInt32}",
    # Quotes and comments before the last placeholder: the scan reads every token, and the
    # placeholder in the comment is not one.
    "SELECT 'it''s' AS a, /* {gone:String} */ b FROM t -- {gone2:String}\n"
    "WHERE c = {c:String} AND d = {d:UInt8}",
    # A ';' inside a string and one at the end.
    "SELECT 'a;b' AS x FROM t WHERE k = {k:String};",
    "SELECT 1; SELECT 2",
    "WITH q AS (SELECT {v:Array(Float32)} AS v) SELECT * FROM q; -- done",
    "SELECT $tag$ {inside:String}; $tag$ AS h, {p:String}",
    "INSERT INTO t SELECT {x:String}",
    "ALTER TABLE t DELETE WHERE k = {k:String}",
    "",
)


def _call(name: str, scan: Any, sql: str) -> Any:
    return scan(sql, ()) if name == "_server_bind_matches" else scan(sql)


def test_the_cached_scans_are_for_the_locked_driver_release() -> None:
    # On another release, delete `_cache_sql_scans` if the driver runs these scans in its C
    # scanner or caches their answers itself. If not, check `_HOLDERS`, the signatures
    # below, that each scan still reads nothing but its arguments, and that the clients
    # still call the scans in the caller's context (`_cacheable` reads it), then add the
    # release to `_SQL_SCAN_DRIVERS`.
    upgrade = "another clickhouse-connect release: see this test's checklist"
    lock = tomllib.loads((Path(__file__).parents[2] / "uv.lock").read_text())
    locked = next(p["version"] for p in lock["package"] if p["name"] == "clickhouse-connect")
    assert locked in ch._SQL_SCAN_DRIVERS, upgrade
    assert version("clickhouse-connect") in ch._SQL_SCAN_DRIVERS, upgrade
    signatures = {
        name: list(inspect.signature(getattr(binding, name)).parameters) for name in _HOLDERS
    }
    assert signatures == {
        "_server_bind_matches": ["query", "binary_names"],
        "_query_is_read_only": ["query"],
        "_strip_trailing_semicolons": ["query"],
    }, upgrade


def test_every_driver_module_that_calls_a_scan_calls_the_cached_one() -> None:
    for name, modules in _HOLDERS.items():
        cached = getattr(binding, name)
        assert inspect.unwrap(cached) is not cached, name
        for module in modules:
            assert getattr(module, name) is cached, (module.__name__, name)
    assert httpcommon._query_is_read_only is inspect.unwrap(binding._query_is_read_only)
    holding = {
        (module.__name__, name)
        for module_name, module in list(sys.modules.items())
        if module_name.startswith("clickhouse_connect")
        for name in _HOLDERS
        if name in vars(module)
    }
    assert holding == {(m.__name__, name) for name, ms in _HOLDERS.items() for m in ms} | {
        (httpcommon.__name__, "_query_is_read_only")
    }


def test_another_driver_release_imports_no_private_driver_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A release that moved a private module: importing it fails.
    monkeypatch.delattr(clickhouse_connect.driver, "_backendclient")
    monkeypatch.setitem(sys.modules, "clickhouse_connect.driver._backendclient", None)
    monkeypatch.setattr(ch, "_DRIVER_RELEASE", "1.15.0")
    scans = {name: getattr(binding, name) for name in _HOLDERS}
    ch._cache_sql_scans()
    assert {name: getattr(binding, name) for name in _HOLDERS} == scans


@pytest.mark.parametrize("sql", _STATEMENTS)
def test_a_cached_answer_is_the_driver_answer(sql: str) -> None:
    for name in _HOLDERS:
        cached = getattr(binding, name)
        own = _call(name, inspect.unwrap(cached), sql)
        for _ in range(2):  # at least the second call reads the cache
            assert _call(name, cached, sql) == own
    driver_read_only = inspect.unwrap(binding._query_is_read_only)
    assert binding._query_is_read_only(sql.encode()) == driver_read_only(sql.encode())


def _bound(sql: str, params: dict[str, Any]) -> tuple[Any, ...]:
    context = QueryContext(query=sql, parameters=params)
    return (
        bind_query(sql, params),
        context.final_query,
        context.bind_params,
        binding._query_is_read_only(context.final_query),
    )


@pytest.mark.parametrize("sql", _STATEMENTS)
def test_a_statement_binds_as_with_the_driver_scans(
    sql: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    params = {"org": "o", "n": 3, "c": "x", "d": 1, "k": "k;'", "v": [0.5], "p": "y", "x": "z"}
    _bound(sql, params)  # fills the cache, so the next call reads it
    with_cached = _bound(sql, params)
    own = {name: inspect.unwrap(getattr(binding, name)) for name in _HOLDERS}
    with monkeypatch.context() as m:
        for name, modules in _HOLDERS.items():
            for module in modules:
                m.setattr(module, name, own[name])
        assert _bound(sql, params) == with_cached


def test_a_binary_value_is_left_out_of_the_placeholders() -> None:
    sql = "SELECT {a:String}, {$b$:String}"
    assert binding._server_bind_matches(sql, {"$b$": b""}.keys()) == [("a", "String")]


@pytest.fixture
def scanned(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The texts the counting scans read; `_cache_sql_scans` has wrapped them in place of the
    driver's."""
    texts: list[Any] = []

    def read_only(sql: Any) -> bool:
        texts.append(sql)
        return False

    def strip(sql: Any) -> Any:
        texts.append(sql)
        return sql

    def bind_matches(sql: str, binary_names: Any) -> list[tuple[str, str]]:
        texts.append(sql)
        return [("a", "String")]

    counting = {
        "_server_bind_matches": bind_matches,
        "_query_is_read_only": read_only,
        "_strip_trailing_semicolons": strip,
    }
    for name, modules in _HOLDERS.items():
        for module in modules:
            monkeypatch.setattr(module, name, counting[name])
    ch._cache_sql_scans()
    return texts


def _scan_each(sql: str) -> None:
    for name in _HOLDERS:
        _call(name, getattr(binding, name), sql)


def test_a_text_is_scanned_once(scanned: list[Any]) -> None:
    for _ in range(2):
        _scan_each("SELECT 1")
    assert scanned == ["SELECT 1"] * 3


def test_a_call_with_binary_values_is_scanned_each_time(scanned: list[Any]) -> None:
    matches = binding._server_bind_matches
    sql = "SELECT {a:String}, {$b$:String}"
    for _ in range(2):
        matches(sql, {"$b$"})
    assert scanned == [sql] * 2


def test_each_caller_gets_a_list_of_its_own(scanned: list[Any]) -> None:
    matches = binding._server_bind_matches
    sql = "SELECT {a:String}"
    matches(sql, ()).append(("changed", "String"))
    assert matches(sql, ()) == [("a", "String")]
    assert scanned == [sql]


def test_bytes_and_longer_texts_are_scanned_each_time(scanned: list[Any]) -> None:
    longest = "SELECT " + "1" * (ch._SQL_SCAN_MAX_CHARS - len("SELECT "))
    longer = longest + "1"
    for sql in (b"SELECT 1", longer, longest):
        for _ in range(2):
            binding._query_is_read_only(sql)
    assert scanned == [b"SELECT 1", b"SELECT 1", longer, longer, longest]


_BLOCKS = pytest.mark.parametrize(
    "block",
    [ch.uncaptured, lambda: ch.as_analyst("analyst", "pw", {})],
    ids=["uncaptured", "as_analyst"],
)


@_BLOCKS
def test_a_secret_or_an_analyst_text_is_scanned_each_time(
    block: Callable[[], AbstractContextManager[None]], scanned: list[Any]
) -> None:
    sql = "CREATE USER u IDENTIFIED WITH sha256_password BY 'secret'"
    with block():
        for _ in range(2):
            _scan_each(sql)
    assert scanned == [sql] * 6
    # Outside the block the same text is cached.
    for _ in range(2):
        _scan_each(sql)
    assert scanned == [sql] * 9


class _Sent(Exception):
    """Stops a read where the driver would send it."""


@_BLOCKS
async def test_the_async_driver_scans_a_read_in_the_callers_context(
    block: Callable[[], AbstractContextManager[None]],
    scanned: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `_cacheable` reads the block from the context the driver scans in.
    driver = asyncclient.AsyncClient("http", "127.0.0.1", 1)

    async def execute_query(*args: Any) -> None:
        raise _Sent

    monkeypatch.setattr(driver._backend, "execute_query", execute_query)

    async def read() -> None:
        with pytest.raises(_Sent):
            await driver.query("SELECT {a:String}", parameters={"a": "x"})

    with block():
        await read()
        once = len(scanned)
        await read()
    assert once and len(scanned) == 2 * once
    # Outside the block the first read fills the cache and the second scans nothing.
    await read()
    filled = len(scanned)
    await read()
    assert len(scanned) == filled


@_BLOCKS
async def test_chdb_worker_thread_scans_in_the_callers_context(
    block: Callable[[], AbstractContextManager[None]], scanned: list[Any]
) -> None:
    # chDB runs the driver on a worker thread, in a copy of the caller's context.
    client = chdb.AsyncChdbClient(size=1)
    sql = "SELECT 1"
    with block():
        for _ in range(2):
            await client._run(lambda: _scan_each(sql))
    await client.close()
    assert scanned == [sql] * 6
