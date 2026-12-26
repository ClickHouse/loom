"""The one repository a caller's grants let it read answers a code call that names none,
and says so. With a grant on a second one the same call is refused, naming both.

The grants are rows of ClickHouse that the gate reads, and the calls go through `/mcp`; only
the configured repositories are the test's own."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.code.domain.index import repos
from server.core import pg, ttl_cache
from server.core.ch import get_client
from server.settings import settings
from tests.integration._in_process import served
from tests.integration._resources import unique_org
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.skipif(
    pg.enabled(), reason="writes grants to ClickHouse, which the Postgres authority does not read"
)


async def _grant(org: str, namespace: str) -> None:
    row = {
        "org": org,
        "namespace": namespace,
        "subject": "reader",
        "role": "viewer",
        "status": "active",
        "granted_at": datetime.now(UTC).replace(tzinfo=None),
        "granted_by": "it",
        "revoked_at": None,
        "version": time.time_ns(),
    }
    await get_client().insert(
        "loom.namespace_grants", [row], settings={"async_insert": 0, "wait_for_async_insert": 1}
    )
    ttl_cache.clear_all()  # as after the seconds a server keeps a grant and a default


async def _ask(
    client: httpx.AsyncClient, token: str, method: str, params: dict[str, Any]
) -> dict[str, Any]:
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    headers = {"Authorization": f"Bearer {token}"}
    answer = await client.post("/mcp?toolset=coding", json=request, headers=headers)
    assert answer.status_code == 200, answer.text
    result: dict[str, Any] = answer.json()["result"]
    return result


async def _told_and_answered(client: httpx.AsyncClient, token: str) -> tuple[str, dict[str, Any]]:
    """The instructions of a connection that names no repository, and its unnamed search."""
    opened = await _ask(client, token, "initialize", {"clientInfo": {"name": "Cursor"}})
    call = {"name": "loom_code_search", "arguments": {"query": "parse a record"}}
    return opened["instructions"], await _ask(client, token, "tools/call", call)


async def test_one_grant_gives_a_default_and_a_second_takes_it_back(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    org = unique_org("code-default")
    entries = [
        repo_config(org=org, namespace=f"code-{name}", repo=f"acme/{name}")
        for name in ("app", "docs", "other")
    ]
    monkeypatch.setattr(repos, "_configured_entries", lambda: entries)
    monkeypatch.setattr(settings, "code_org", org)
    monkeypatch.setattr(settings, "code_namespace", "")
    token = mint_test_token(org=org, namespaces=["personal"], subject="reader", roles=["viewer"])
    async with served(monkeypatch) as client:
        await _grant(org, "code-app")
        told_of_one, answered = await _told_and_answered(client, token)
        await _grant(org, "code-docs")
        told_of_two, refused = await _told_and_answered(client, token)
    ttl_cache.clear_all()

    assert "Code tools answer from `acme/app`, the only repository you can read" in told_of_one
    assert answered["isError"] is False, answered
    body = answered["structuredContent"]
    assert next(iter(body)) == "source_note" and body["source_basis"] == "only_readable"
    assert body["source_note"].startswith(
        "From `acme/app`, the only repository you can read here. If your checkout is another "
        "one, these paths and lines are not in your files: use grep and Read."
    )

    assert "This connection is not bound to a repository" in told_of_two
    assert "`acme/app`" in told_of_two and "`acme/docs`" in told_of_two
    assert "acme/other" not in told_of_two
    assert refused["isError"] is True
    error = refused["structuredContent"]
    assert error["namespaces"] == ["code-app", "code-docs"]
    assert error["message"].endswith(
        f"set the header `X-Loom-Code-Scope: {org}/code-app` in the project's own MCP config, "
        "not in a user-wide one."
    )
