"""`server.knowledge.app.source_draw`: the scope each entry point of a source opens, whom it
draws as, how long it waits for the budget, and the budget an add's probes draw on before
the source exists. The budgets live in the unit suite's in-memory store
(`upstream_budgets`)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.clients import upstream_draw
from server.clients.upstream_draw import BudgetDenied
from server.core import gcra
from server.core.upstream_budget import BudgetKey
from server.knowledge.app import source_draw
from server.knowledge.domain.sources import KnowledgeSource
from server.operations.base import Role
from tests.unit.upstream_budget_fake import FakeBudgets

ORG, NS = "acme", "eng"
SRC = KnowledgeSource(ORG, NS, "wiki", "notion", "s-1")
KEY = BudgetKey(ORG, "source:s-1", "notion", "default")


def _pause(budgets: FakeBudgets, key: BudgetKey, seconds: float) -> None:
    budgets.rows[key] = replace(gcra.EMPTY, paused_until=budgets.now + seconds)


async def test_a_live_scope_draws_as_the_caller_else_as_the_one_anonymous_caller(
    upstream_budgets: FakeBudgets,
) -> None:
    with source_draw.live_scope(SRC) as s:
        await upstream_draw.draw()
    assert (s.cls, s.principal) == ("live", source_draw.ANONYMOUS)
    caller = AuthInfo(
        subject="alice", org=ORG, namespaces=(NS,), roles=(Role.VIEWER,), is_service_account=False
    )
    bound = current_auth_var.set(caller)
    try:
        with source_draw.live_scope(SRC):
            await upstream_draw.draw()
    finally:
        current_auth_var.reset(bound)
    assert upstream_budgets.share(KEY, "alice").cls == "live"
    with source_draw.sync_scope(SRC, deadline=upstream_draw._monotonic() + 60):
        await upstream_draw.draw()
    assert upstream_budgets.share(KEY, "sync").cls == "sync"


async def test_a_live_call_waits_out_a_short_refusal_and_never_one_past_its_deadline(
    upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    _pause(upstream_budgets, KEY, source_draw.LIVE_WAIT_S - 1)
    with source_draw.live_scope(SRC):
        await upstream_draw.draw()
    _pause(upstream_budgets, KEY, source_draw.LIVE_WAIT_S + 1)
    with source_draw.live_scope(SRC), pytest.raises(BudgetDenied):
        await upstream_draw.draw()
    _pause(upstream_budgets, KEY, 2)
    with (
        source_draw.live_scope(SRC, deadline=upstream_draw._monotonic() + 1),
        pytest.raises(BudgetDenied),
    ):
        await upstream_draw.draw()
    assert budget_waits == [pytest.approx(source_draw.LIVE_WAIT_S - 1)]


async def test_every_attempt_to_add_one_name_draws_on_one_budget(
    upstream_budgets: FakeBudgets,
) -> None:
    for kind in ("notion", "notion", "slack"):
        with source_draw.adding_scope(ORG, NS, "wiki", kind):
            await upstream_draw.draw()
    with source_draw.adding_scope(ORG, NS, "handbook", "notion"):
        await upstream_draw.draw()
    keys = list(upstream_budgets.rows)
    assert [(k.upstream, upstream_budgets.grants(k)) for k in keys] == [
        ("notion", 2),
        ("slack", 1),
        ("notion", 1),
    ]
    # One credential id per name, whatever the kind; never a source's own.
    wiki, handbook = {keys[0].credential_id, keys[1].credential_id}, keys[2].credential_id
    assert len(wiki) == 1 and handbook not in wiki
    assert all(k.credential_id.startswith("adding:") for k in keys)
