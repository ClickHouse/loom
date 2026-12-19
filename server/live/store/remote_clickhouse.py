"""Statements on a registered ClickHouse target, read raw and parsed on the event loop.

clickhouse-connect's own query path parses the native format in the loop's default
executor, so a slow target would hold the threads Loom's own ClickHouse reads need. Every
statement here goes through `raw_query`, whose body comes uncompressed, and each line is
parsed on the loop. A client's own start-up statements are its only native reads, once,
under the connection bound.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any, Final

from server.core.remote_ch import connect

CREDENTIAL_PURPOSE: Final = "live_sources.credential"
# The bound of a connection and of each check statement.
# not a setting: a protocol bound, alike on every deployment
_CONNECT_TIMEOUT_S: Final = 10.0


@asynccontextmanager
async def connection(
    target: Mapping[str, Any],
    *,
    password: str,
    address: str,
    query_settings: Mapping[str, Any] | None = None,
) -> AsyncIterator[Any]:
    """A client of `target` (its `host`, `port`, `secure`, `database` and `login`) pinned
    to the vetted `address`, sending no `readonly` of its own: a user the target holds at
    `readonly = 1` refuses a statement that sets it. Closed on exit."""
    client = await asyncio.wait_for(
        connect(
            target["host"],
            address=address,
            port=target["port"],
            secure=target["secure"],
            database=target["database"],
            user=target["login"],
            password=password,
            client_name="loom-live",
            send_receive_timeout=int(_CONNECT_TIMEOUT_S),
            query_settings=dict(query_settings or {}),
            readonly=None,
        ),
        timeout=_CONNECT_TIMEOUT_S,
    )
    try:
        yield client
    finally:
        await client.close()


async def _raw(
    client: Any,
    sql: str,
    params: Mapping[str, Any] | None,
    fmt: str,
    settings: Mapping[str, Any] | None,
    headers: Mapping[str, str] | None = None,
) -> list[Any]:
    body = await asyncio.wait_for(
        client.raw_query(
            sql,
            parameters=dict(params or {}),
            settings=dict(settings or {}),
            fmt=fmt,
            transport_settings=dict(headers or {}),
        ),
        timeout=_CONNECT_TIMEOUT_S,
    )
    return [json.loads(line) for line in bytes(body).splitlines() if line.strip()]


async def query(
    client: Any,
    sql: str,
    params: Mapping[str, Any] | None = None,
    *,
    settings: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """The rows of one bounded statement, each as a dict. `headers` go with the request
    (a trace context)."""
    return await _raw(client, sql, params, "JSONEachRow", settings, headers)


async def columns(
    client: Any,
    sql: str,
    params: Mapping[str, Any] | None = None,
    *,
    settings: Mapping[str, Any] | None = None,
) -> list[tuple[str, str]]:
    """The (name, type) pairs of the columns a statement answers: its first two lines."""
    names, types, *_ = await _raw(
        client, sql, params, "JSONCompactEachRowWithNamesAndTypes", settings
    )
    return list(zip(names, types, strict=True))
