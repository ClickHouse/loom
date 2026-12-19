"""A live search of a connected source draws its native calls from the source's upstream
budget as a live caller, waiting for it no longer than the search's deadline; a budget
that refuses past that deadline leaves the upstream unasked."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

import httpx
import pytest

from server.clients import upstream_draw
from server.clients._checked_access import CheckedAccess
from server.core import gcra
from server.core.upstream_budget import BudgetKey
from server.knowledge.app import live_provider_search, live_search
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.live.domain.model import Leg, LegContext, LegFailure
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


def _leg(deadline: float) -> tuple[Leg, dict[str, live_search.Contribution]]:
    parts: dict[str, live_search.Contribution] = {}
    ask = live_search._Ask(SOURCE, 3)
    runner = live_search._connected_runner("acme", ask, deadline, parts)
    return live_search._leg(ask, "plan", runner), parts


def _context(leg_deadline: float) -> LegContext:
    return LegContext(
        org="acme",
        request_id="r",
        index=0,
        deadline=leg_deadline,
        request_deadline=leg_deadline,
        principal="p",
        traceparent="",
        nonce="n",
    )


async def test_the_live_scope_is_opened_with_the_leg_deadline(seen: Seen) -> None:
    deadline = time.monotonic() + 30
    leg_deadline = deadline - 10
    leg, parts = _leg(deadline)
    answer = await leg.runner(leg, _context(leg_deadline))
    assert answer.items == () and parts[leg.id].hits == ()
    assert seen == [("/v1/search", "live", leg_deadline, "connection:conn-1")]


async def test_a_denied_draw_leaves_zero_upstream_requests(
    seen: Seen, upstream_budgets: FakeBudgets
) -> None:
    upstream_budgets.rows[KEY] = replace(gcra.EMPTY, paused_until=upstream_budgets.now + 60)
    deadline = time.monotonic() + 5
    leg, parts = _leg(deadline)
    with pytest.raises(LegFailure) as limited:
        await leg.runner(leg, _context(deadline))
    # The leg reads rate limited with the budget's wait, and says nothing of the source's
    # health.
    assert limited.value.state == "rate_limited" and limited.value.breaker is False
    assert limited.value.retry_after_s is not None and limited.value.retry_after_s > 0
    assert seen == [] and parts == {}
