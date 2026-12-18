"""`server.clients.upstream_draw`: a draw outside a scope fails closed, a refusal is waited
out only while it fits the scope, a store that does not answer stops every later draw of
the scope, the declared and documented rates, the principal each class draws as, what an
answer reports, and the credential a budget names. The budgets live in the unit suite's
in-memory store (`upstream_budgets`)."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.clients import upstream_draw
from server.clients.upstream_draw import BudgetDenied
from server.core import gcra, upstream_budget
from server.core.upstream_budget import BudgetKey, Declared
from server.operations.base import Role
from tests.unit.upstream_budget_fake import FakeBudgets

ORG, CRED, UPSTREAM = "acme", "source:s-1", "notion"
KEY = BudgetKey(ORG, CRED, UPSTREAM, "default")


@pytest.fixture
def reports(monkeypatch: pytest.MonkeyPatch) -> list[tuple[BudgetKey, int, Declared | None]]:
    sent: list[tuple[BudgetKey, int, Declared | None]] = []
    report = upstream_budget.report

    async def counted(key, status, headers, *, declared=None):
        sent.append((key, status, declared))
        return await report(key, status, headers, declared=declared)

    monkeypatch.setattr(upstream_budget, "report", counted)
    return sent


def _pause(budgets: FakeBudgets, key: BudgetKey, seconds: float) -> None:
    budgets.rows[key] = replace(gcra.EMPTY, paused_until=budgets.now + seconds)


def _scope(**kw):
    kw.setdefault("credential_id", CRED)
    kw.setdefault("upstream", UPSTREAM)
    return upstream_draw.scope(ORG, kw.pop("cls", "sync"), **kw)


async def test_a_draw_outside_a_scope_fails_closed(upstream_budgets: FakeBudgets) -> None:
    with pytest.raises(RuntimeError):
        await upstream_draw.draw()
    assert upstream_budgets.log == []


async def test_a_refusal_that_fits_the_deadline_is_waited_out(
    upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    _pause(upstream_budgets, KEY, 0.4)
    with _scope(deadline=time.monotonic() + 5):
        await upstream_draw.draw()
    assert budget_waits == [pytest.approx(0.4)]
    assert upstream_budgets.grants(KEY) == 1


async def test_a_refusal_past_the_deadline_raises_with_the_pause(
    upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    _pause(upstream_budgets, KEY, 30)
    with _scope(deadline=time.monotonic() + 5) as s, pytest.raises(BudgetDenied) as denied:
        await upstream_draw.draw()
    until = datetime.fromtimestamp(upstream_budgets.now + 30, tz=UTC)
    assert (denied.value.reason, denied.value.paused_until) == ("paused", until)
    assert denied.value.retry_after_s == pytest.approx(30)
    assert s.paused_until == until
    assert budget_waits == [] and upstream_budgets.grants(KEY) == 0


async def test_a_refusal_longer_than_the_longest_wait_raises(
    upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    _pause(upstream_budgets, KEY, 12)
    with _scope(max_wait_s=10), pytest.raises(BudgetDenied):
        await upstream_draw.draw()
    _pause(upstream_budgets, KEY, 8)
    with _scope(max_wait_s=10):
        await upstream_draw.draw()
    assert budget_waits == [pytest.approx(8)]


async def test_after_the_store_fails_every_draw_of_the_scope_raises_without_asking(
    monkeypatch: pytest.MonkeyPatch, upstream_budgets: FakeBudgets
) -> None:
    reads: list[BudgetKey] = []
    read = upstream_budgets.read

    async def counted(key: BudgetKey):
        reads.append(key)
        return await read(key)

    monkeypatch.setattr(upstream_budgets, "read", counted)
    upstream_budgets.down = True
    with _scope() as s:
        with pytest.raises(upstream_budget.Unavailable):
            await upstream_draw.draw()
        assert s.unavailable and len(reads) == 1
        upstream_budgets.down = False
        with pytest.raises(upstream_budget.Unavailable):
            await upstream_draw.draw("other")
        assert len(reads) == 1
    # A new scope asks the store again.
    with _scope():
        await upstream_draw.draw()
    assert len(reads) == 2


async def test_the_declared_rate_of_a_class_wins_over_the_documented_one(
    upstream_budgets: FakeBudgets,
) -> None:
    documented = Declared(1.0, burst=1)
    with _scope(declared={"history": Declared(2.0, burst=1)}):
        await upstream_draw.draw("history", documented=documented)
        await upstream_draw.draw("info", documented=documented)
    assert upstream_budgets.state(replace(KEY, method_class="history")).declared_rps == 2.0
    assert upstream_budgets.state(replace(KEY, method_class="info")).declared_rps == 1.0


async def test_each_class_draws_as_its_principal(upstream_budgets: FakeBudgets) -> None:
    with _scope() as s:
        assert (s.cls, s.principal) == ("sync", "sync")
    with _scope(cls="sync", principal="push") as s:
        assert s.principal == "push"
    bound = current_auth_var.set(
        AuthInfo(
            subject="alice",
            org=ORG,
            namespaces=("eng",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        with _scope(cls="live") as s:
            await upstream_draw.draw()
        assert s.principal == "alice"
        assert upstream_budgets.share(KEY, "alice").cls == "live"
    finally:
        current_auth_var.reset(bound)
    with pytest.raises(ValueError), _scope(cls="live"):
        pass


async def test_an_answer_without_a_limit_or_the_same_limit_again_reports_nothing(
    reports: list[tuple[BudgetKey, int, Declared | None]], upstream_budgets: FakeBudgets
) -> None:
    with _scope():
        await upstream_draw.observed(200, {"content-type": "application/json"})
        assert reports == []
        await upstream_draw.observed(200, {"RateLimit-Policy": "100;w=60"})
        await upstream_draw.observed(200, {"RateLimit-Policy": "100;w=60"})
        assert [status for _, status, _ in reports] == [200]
        # A changed limit is reported at once.
        await upstream_draw.observed(200, {"RateLimit-Policy": "50;w=60"})
    assert len(reports) == 2
    assert upstream_budgets.state(KEY).header_rps == pytest.approx(50 / 60)


async def test_a_throttled_answer_reports_and_pauses_the_scope(
    reports: list[tuple[BudgetKey, int, Declared | None]], upstream_budgets: FakeBudgets
) -> None:
    documented = Declared(3.0)
    before = datetime.now(UTC)
    with _scope() as s:
        await upstream_draw.observed(429, {"Retry-After": "30"}, documented=documented)
    assert reports == [(KEY, 429, documented)]
    assert s.paused_until is not None
    assert 29 <= (s.paused_until - before).total_seconds() <= 31
    assert upstream_budgets.paused(KEY) == pytest.approx(30, abs=1)


async def test_an_answer_outside_a_scope_reports_nothing(
    reports: list[tuple[BudgetKey, int, Declared | None]],
) -> None:
    await upstream_draw.observed(429, {"Retry-After": "30"})
    assert reports == []


def test_a_budget_names_a_credential_by_its_id_never_its_secret() -> None:
    ref = upstream_draw.credential_ref
    assert ref(connection_id="c-1", source_id="s-1", sealed_id="sealed-1") == "sealed-1"
    assert ref(connection_id="c-1", source_id="s-1") == "connection:c-1"
    assert ref(connection_id="", source_id="s-1") == "source:s-1"


def test_denial_finds_the_refusal_a_client_error_was_raised_from() -> None:
    refused = BudgetDenied(3.0, None, "rate_limited")
    try:
        try:
            raise refused
        except BudgetDenied as e:
            raise LookupError("rate_limited") from e
    except LookupError as outer:
        assert upstream_draw.denial(outer) is refused
    assert upstream_draw.denial(LookupError("other")) is None
