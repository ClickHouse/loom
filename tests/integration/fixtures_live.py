"""A live source registered on the test's own ClickHouse, served by the real HTTP router
and MCP endpoint in this process, and the Python SDK and the `loom` CLI pointed at them.

`registered` adds a live source over the run's error events, stores its spec and approves
it as a namespace admin, so its operations serve: by default the parity source
`team/parity`, whose one operation `count_by_service` takes two typed parameters
(`tests/fixtures/live/spec_parity.json`). The SDK and the CLI reach the app through
`_cli_in_process.answer_here`, each in a thread of its own, since each request it sends is
answered on the test's loop."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration._live_targets import LiveTargets, host, post, token
from tests.integration._resources import unique_org

ROOT = Path(__file__).resolve().parents[2]
SPECS = ROOT / "tests" / "fixtures" / "live"
# The role that registers and approves a live source.
ADMIN = "admin"
NAMESPACE, NAME, OPERATION = "team", "parity", "count_by_service"
SINCE = "2026-01-01T00:00:00Z"
# The parity operation's parameters, which answer one row: the seeded `api` errors.
PARAMS = {"service": "api", "since": SINCE}
API_ERRORS = 3
_ERRORS = [
    *((i, "2026-03-01 10:00:00", "api", "error", f"timeout {i}") for i in range(1, 4)),
    (4, "2026-03-01 11:00:00", "web", "error", "bad gateway"),
    (5, "2025-12-01 09:00:00", "api", "error", "before the window"),
]


@pytest_asyncio.fixture
async def live_app(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """The real operations, gates, handlers and request tail over HTTP and MCP, on a
    server that requires a token, in this process, with the test ClickHouse's host listed
    for live sources; every replica runs this build's migrations."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from fastapi import FastAPI

    from server.auth import machines, revocation
    from server.auth.context import set_current_auth
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport import mcp as mcp_transport

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "live_private_hosts", host())

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(machines, "fleet_state", every_replica_current)
    async with _in_process.stores():
        await revocation.refresh()
        app = FastAPI()
        http_transport.attach(app)
        mcp_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    set_current_auth(None)


@dataclass(frozen=True)
class Registered:
    """An approved live source and the tokens that read and manage it."""

    org: str
    namespace: str
    name: str
    admin: str
    viewer: str

    def address(self, operation: str = OPERATION) -> str:
        return f"{self.namespace}/{self.name}/{operation}"


def _errors(targets: LiveTargets) -> None:
    """The run database's error events, `_ERRORS`."""
    db = targets.database
    targets.ch.command(
        f"CREATE TABLE {db}.errors (id UInt64, ts DateTime64(3, 'UTC'), service String, "
        "level String, message String) ENGINE = MergeTree ORDER BY (service, ts)"
    )
    rows = ", ".join(
        f"({i}, '{ts}', '{service}', '{level}', '{message}')"
        for i, ts, service, level, message in _ERRORS
    )
    targets.ch.command(f"INSERT INTO {db}.errors (id, ts, service, level, message) VALUES {rows}")


def spec(targets: LiveTargets, name: str = "spec_parity.json") -> dict[str, Any]:
    """The spec fixture `name`, its cards keyed by the run database's tables."""
    raw: dict[str, Any] = json.loads((SPECS / name).read_text(encoding="utf-8"))
    raw["cards"] = {
        f"{targets.database}.{key.split('.', 1)[1]}": card for key, card in raw["cards"].items()
    }
    return raw


async def registered(
    client: httpx.AsyncClient,
    mint: Callable[..., str],
    targets: LiveTargets,
    *,
    org: str | None = None,
    namespace: str = NAMESPACE,
    name: str = NAME,
    raw: dict[str, Any] | None = None,
) -> Registered:
    """A live source `name` of `namespace` over the run's error events, added, its spec
    (`raw`, by default the parity spec) stored and approved by a namespace admin, and the
    cards run the approval started ended."""
    from server.core import background

    _errors(targets)
    user = targets.user(
        f"live_{name}".replace("-", "_"), grants=["GRANT SELECT ON {db}.errors TO {user}"]
    )
    org = org or unique_org("live-parity")
    admin = token(mint, org, namespace, ADMIN)
    where = {"org": org, "namespace": namespace, "name": name}
    body = {**where, **user, "objects": [*user["objects"], f"{targets.database}.errors"]}
    added = await post(client, admin, "live.source.add", body)
    assert added.status_code == 200, added.text[:800]
    stored = await post(
        client, admin, "live.source.set_spec", {**where, "spec": raw or spec(targets)}
    )
    assert stored.status_code == 200, stored.text[:800]
    digest = stored.json()["digest"]
    approved = await post(client, admin, "live.source.approve", {**where, "digest": digest})
    assert approved.status_code == 200, approved.text[:800]
    assert approved.json()["check_state"] == "ready", approved.text[:800]
    assert await background.drain_task_sets(timeout_s=30)
    return Registered(org, namespace, name, admin, token(mint, org, namespace, "viewer"))


def answered_here(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    bearer: str,
    *,
    unserved: frozenset[str] = frozenset(),
) -> None:
    """Point the SDK and the CLI at `client` with `bearer` as their key. A path in
    `unserved` is answered as by a server that predates its op: a route it does not
    have."""
    from tests.integration._cli_in_process import answer_here

    async def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path in unserved:
            return httpx.Response(404, json={"detail": "Not Found"})
        r = await client.request(
            request.method, request.url.path, content=request.content, headers=request.headers
        )
        return httpx.Response(r.status_code, content=r.content, headers=r.headers)

    answer_here(answer, monkeypatch, tmp_path, token=bearer)


async def in_thread[T](call: Callable[[], Awaitable[T]]) -> T:
    """`call()` on a loop of its own in a thread, as the SDK runs beside the app."""
    return await asyncio.to_thread(asyncio.run, call())  # type: ignore[arg-type]


async def mcp(
    client: httpx.AsyncClient,
    bearer: str,
    method: str,
    params: dict[str, Any],
    *,
    toolset: str = "context",
    session: str = "",
) -> httpx.Response:
    """One MCP request on `toolset`, answered without a protocol error."""
    r = await client.post(
        f"/mcp?toolset={toolset}",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={
            "Authorization": f"Bearer {bearer}",
            "Accept": "application/json, text/event-stream",
            "Mcp-Session-Id": session or uuid.uuid4().hex,
        },
        timeout=60.0,
    )
    assert r.status_code == 200 and "error" not in r.json(), r.text[:500]
    return r


async def tool(
    client: httpx.AsyncClient,
    bearer: str,
    name: str,
    arguments: dict[str, Any],
    *,
    session: str = "",
) -> dict[str, Any]:
    """The result of one `tools/call` of `name` on the `context` listing."""
    r = await mcp(
        client, bearer, "tools/call", {"name": name, "arguments": arguments}, session=session
    )
    result: dict[str, Any] = r.json()["result"]
    return result
