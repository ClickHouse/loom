"""A search formats its query vector into parameter text once, and every statement that
binds it sends that text: the bytes clickhouse-connect would build from the list."""

from __future__ import annotations

import random
import struct
from datetime import UTC
from typing import Any

import pytest
from clickhouse_connect.driver import binding
from clickhouse_connect.driver.binding import bind_query, format_bind_value

import server.core.ch as ch_mod
from server.core.ch import QueryVector, driver_params
from server.memory.app.retrieval import vector_search
from server.memory.app.search.embed import _bounded_embed
from server.memory.domain.search_types import SearchQuery

DIM = 64
SQL = "SELECT cosineDistance(v, {q:Array(Float32)}) AS d FROM t WHERE org = {org:String}"


def _f32(x: float) -> float:
    return float(struct.unpack("f", struct.pack("f", x))[0])


def _vectors() -> list[list[float]]:
    rng = random.Random(7)
    draws = [
        lambda: rng.gauss(0.0, 0.05),
        lambda: _f32(rng.gauss(0.0, 0.05)),
        lambda: rng.uniform(-2.2250738585072014e-308, 2.2250738585072014e-308),  # denormal
        lambda: _f32(rng.uniform(-1.1754943508222875e-38, 1.1754943508222875e-38)),
        lambda: -0.0,
        lambda: rng.choice([5e-324, -5e-324, 1e300, -1e-300, 1.0, 0.1, 1 / 3]),
    ]
    out = [[rng.choice(draws)() for _ in range(3072)] for _ in range(20)]
    out.append([0.0, -0.0, 5e-324, -5e-324, _f32(1.4e-45), _f32(1e-40)])
    out.append([])
    return out


@pytest.mark.parametrize("vector", _vectors())
def test_the_text_is_the_drivers_own(vector: list[float]) -> None:
    qv = QueryVector(vector)
    assert qv == vector
    assert qv.param_text == format_bind_value(vector)
    sent = bind_query(SQL, driver_params({"q": qv, "org": "o"}), UTC)
    assert sent == bind_query(SQL, {"q": vector, "org": "o"}, UTC)


def test_other_parameters_pass_as_they_are() -> None:
    ids, vector = ["a"], [0.5]
    params = driver_params({"q": vector, "ids": ids})
    assert params["q"] is vector and params["ids"] is ids
    assert driver_params(None) == {}


class _Result:
    column_names: tuple[str, ...] = ()
    column_types: tuple[Any, ...] = ()
    result_rows: list[tuple[Any, ...]] = []
    summary = None


class _Connection:
    """Binds each statement as clickhouse-connect does and answers no rows."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def query(self, sql: str, parameters: Any = None, **_: Any) -> _Result:
        self.sent.append(dict(parameters or {}))
        bind_query(sql, parameters or {}, UTC)
        return _Result()


class _Driver:
    """The server's async driver over one `_Connection`."""

    def __init__(self, conn: _Connection) -> None:
        self.conn = conn

    async def query(self, sql: str, parameters: Any = None, **_: Any) -> _Result:
        return self.conn.query(sql, parameters)


def _chdb_driver(conn: _Connection) -> Any:
    """Loom Lite's chDB client, which binds on its own threads, over `conn`."""
    from server.core import chdb

    client = chdb.AsyncChdbClient(size=2)
    client._client = lambda: conn  # type: ignore[method-assign]
    return client


class _Embedder:
    model_name = "m"

    async def embed(self, _text: str) -> list[float]:
        rng = random.Random(3)
        return [rng.gauss(0.0, 0.05) for _ in range(DIM)]


@pytest.mark.parametrize("make_driver", [_Driver, _chdb_driver], ids=["server", "chdb"])
async def test_one_search_pass_formats_its_vector_once(
    monkeypatch: pytest.MonkeyPatch, make_driver: Any
) -> None:
    from server.core import ch_schema_guard

    async def nothing_pending(**_: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(ch_schema_guard, "pending_tables", nothing_pending)
    ch_mod.describe_cache_clear()

    driver_format = binding.format_bind_value
    formats = 0

    def counted(value: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal formats
        if isinstance(value, list) and len(value) == DIM:
            formats += 1
        return driver_format(value, *args, **kwargs)

    monkeypatch.setattr(binding, "format_bind_value", counted)

    vector = await _bounded_embed(_Embedder(), "where does the user live")
    conn = _Connection()
    driver = make_driver(conn)
    client = ch_mod.CHClient()
    client._client = driver
    q = SearchQuery(
        org="o",
        namespace="ns",
        scope="private",
        agent="*",
        embedding_model="m",
        query_vec=vector,
        top_k=5,
        query_text="where does the user live",
        execution_planes=["fact", "chunk", "lexical"],
    )
    try:
        await vector_search(q, ch=client)
    finally:
        if hasattr(driver, "close"):
            await driver.close()

    texts = [str(p["q"]) for p in conn.sent if "q" in p]
    assert len(texts) >= 3, texts  # the fact, chunk and lexical statements
    assert formats == 0, f"the driver formatted the vector {formats} times"
    assert all(t is texts[0] for t in texts)
    assert texts[0] == driver_format(list(vector))
