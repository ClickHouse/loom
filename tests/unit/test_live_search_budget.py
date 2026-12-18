"""A live search of a connected source draws its native calls from the source's upstream
budget as a live caller, waiting for it no longer than the search's deadline; a budget
that refuses past that deadline leaves the upstream unasked."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

import httpx
import pytest

from server.clients import _vendor, upstream_draw
from server.clients._checked_access import CheckedAccess
from server.core import gcra
from server.core.upstream_budget import BudgetKey
from server.knowledge.app import live_provider_search, live_search
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from tests.unit.upstream_budget_fake import FakeBudgets

SOURCE = KnowledgeSource(
    org="acme",
    namespace="ns",
    name="docs",
    kind="notion",
    source_id="s-1",
    credential_mode="connected",
    access=MIRRORED_ACCESS,
    owner_subject="asker@example.com",
    connection_id="conn-1",
    items=[{"type": "page", "id": "12345678-1234-1234-1234-123456789abc"}],
)
KEY = BudgetKey("acme", "connection:conn-1", "notion", "default")

Seen = list[tuple[str, Any, Any, Any]]


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> Seen:
    """Each request the search sends, with the draw scope it went out in."""
    sent: Seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        s = upstream_draw.current()
        assert s is not None
        sent.append((request.url.path, s.cls, s.deadline, s.credential_id))
        return httpx.Response(200, json={"results": [], "has_more": False})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(live_provider_search, "get_client", lambda: client)

    async def validate() -> None:
        return None

    class _Authority:
        source = SOURCE

        async def run(self, call: Any) -> Any:
            access = CheckedAccess(
                "checked-token", kind="notion", deadline=time.monotonic() + 60, validate=validate
            )
            return await call(access)

    async def resolve(*_a: Any, **_kw: Any) -> _Authority:
        return _Authority()

    monkeypatch.setattr(live_search.connected_accounts, "resolve", resolve)
    return sent


async def test_the_live_scope_is_opened_with_the_search_deadline(seen: Seen) -> None:
    deadline = time.monotonic() + 30
    search_deadline = deadline - 10
    out = await live_search._ask(
        "acme", SOURCE, "plan", top_k=3, deadline=deadline, search_deadline=search_deadline
    )
    assert out is not None and out.hits == ()
    assert seen == [("/v1/search", "live", search_deadline, "connection:conn-1")]


async def test_a_denied_draw_leaves_zero_upstream_requests(
    seen: Seen, upstream_budgets: FakeBudgets
) -> None:
    upstream_budgets.rows[KEY] = replace(gcra.EMPTY, paused_until=upstream_budgets.now + 60)
    with pytest.raises(_vendor.RateLimited) as limited:
        await live_search._ask("acme", SOURCE, "plan", top_k=3, deadline=time.monotonic() + 5)
    assert upstream_draw.denial(limited.value) is not None
    assert seen == []
