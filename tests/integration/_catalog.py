"""`knowledge.catalog` in integration tests: the real operations over HTTP and MCP in this
process, a person's token, a mirrored source's private channel, whether a namespace's
document sets are still being counted, and the wait for them.

A namespace's first catalogue read starts the count of its document sets in the
background and answers at once with the `catalog` leg `partial` (`sets_pending`); a read
after the count ends lists the sets. A test that compares two answers of one namespace
waits for the count first, so both read the same sets.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio

from tests.fixtures.catalog import standing_body
from tests.integration import _in_process, _mirrored_copy

SETS_WAIT_S = 60.0  # the count of a test's few documents ends long before
# The item `private_channel` counts: its key and its name.
PRIVATE_KEY, PRIVATE_NAME = "channel:p", "plans"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The server in this process (`_in_process.served`)."""
    async with _in_process.served(monkeypatch) as client:
        yield client


async def post(client: Any, bearer: str, body: dict[str, Any]) -> Any:
    return await client.post(
        "/v1/knowledge.catalog",
        json=body,
        headers={"Authorization": f"Bearer {bearer}"},
        timeout=60.0,
    )


async def mcp(
    client: Any,
    bearer: str,
    tool: str,
    arguments: dict[str, Any],
    query: str,
    *,
    session: str = "",
) -> Any:
    """The structured answer of one MCP `tools/call`, answered without an error, in the
    MCP session `session` when one is given."""
    params = {"name": tool, "arguments": arguments}
    r = await mcp_request(client, bearer, "tools/call", params, query, session=session)
    result = r.json()["result"]
    assert result["isError"] is False, str(result)[:500]
    return dict(result["structuredContent"])


async def mcp_request(
    client: Any,
    bearer: str,
    method: str,
    params: dict[str, Any],
    query: str,
    *,
    session: str = "",
) -> Any:
    """One MCP request, answered without a protocol error."""
    headers = {"Authorization": f"Bearer {bearer}", "Accept": "application/json"}
    if session:
        headers["Mcp-Session-Id"] = session
    r = await client.post(
        f"/mcp{query}",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers=headers,
        timeout=60.0,
    )
    assert r.status_code == 200 and "error" not in r.json(), r.text[:500]
    return r


def person(org: str, ns: str, subject: str, role: str) -> str:
    """A person's token (no service account) for `role` on `ns`."""
    from server.auth.jwt import mint_token

    return mint_token(
        subject,
        org,
        [ns],
        [role],
        ttl_seconds=600,
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )


async def private_channel(
    org: str, ns: str, member: str, *, chat: str = ""
) -> _mirrored_copy.MirroredCopy:
    """A mirrored source `private` of `ns` with a current listing, and its catalogue rows
    in the mirror: the private item `PRIVATE_KEY`, named `PRIVATE_NAME`, counted 4
    documents under an access list that admits `member` and 9 under one that admits only
    another person, and its four clocks current. With `chat`, a chat source whose private
    channels are read for their members, its channel item `p` named `chat` in its sync
    state under the mirror and in its item row; else a folder-store source. The source's
    copy."""
    from server.knowledge.domain.access_list import AccessList, to_json
    from server.knowledge.domain.catalog_card import access_digest
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import catalog as store
    from server.knowledge.store import sources

    chat_kind: dict[str, Any] = {
        "kind": "slack",
        "item": {"type": "channel", "id": "p"},
        "kind_options": {"private_channels": {"access": "members"}},
    }
    copy = await _mirrored_copy.install(
        org,
        ns,
        "a private plan",
        AccessList(owner=member),
        name="private",
        actor=SYNC_WORKER_ACTOR,
        **(chat_kind if chat else {}),
    )
    if chat:
        # A mirrored source's channels live in its own state under the mirror.
        await sources.write_state(
            org,
            copy.mirror,
            copy.source,
            source_id=copy.source,
            state_value="",
            detail={"slack_channels": {"p": {"name": chat, "status": "ok"}}},
        )
    at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)

    def row(kind: Any, **columns: Any) -> Any:
        return store.stat_row(
            org,
            copy.mirror,
            copy.source,
            home_namespace=ns,
            source_name="private",
            kind=kind,
            computed_at=at,
            **columns,
        )

    def counted(owner: str, n: int) -> Any:
        access = to_json(AccessList(owner=owner))
        return row(
            "count",
            item_key=PRIVATE_KEY,
            access_json=access,
            access_digest=access_digest(access, mirrored=True),
            documents=n,
            oldest_at=at - timedelta(days=9),
            newest_at=at - timedelta(days=1),
        )

    await store.write_stats(
        [
            row(
                "item",
                item_key=PRIVATE_KEY,
                item_name=chat or PRIVATE_NAME,
                item_private=True,
                follow_state="ok",
                confirmation="confirmed",
                listing_state="fresh",
                content_state="current",
            ),
            counted(member, 4),
            counted("other-person", 9),
            row("clocks", body=standing_body(at, clocks=True)),
        ]
    )
    return copy


def sets_pending(answer: dict[str, Any]) -> bool:
    legs = (answer.get("coverage") or {}).get("legs") or []
    return any(leg.get("reason") == "sets_pending" for leg in legs)


async def counted(read: Callable[[], Awaitable[Any]]) -> dict[str, Any]:
    """The first answer of `read` (an HTTP response) whose sets were counted. A blocking
    client's call is read through `asyncio.to_thread`, so the wait never blocks the
    loop."""
    stop = time.monotonic() + SETS_WAIT_S
    while True:
        r = await read()
        assert r.status_code == 200, r.text[:500]
        if not sets_pending(r.json()):
            return dict(r.json())
        assert time.monotonic() < stop, "the namespace's sets were never counted"
        await asyncio.sleep(0.2)
