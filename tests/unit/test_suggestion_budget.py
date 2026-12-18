"""The suggestion pass's cost cap: its own spend against its share of the namespace's daily
cap, the namespace's whole spend against the rest of the cap, which the pass leaves to
every other caller, and, with no cap, its own spend against a fallback. Every other
caller reads the cap as before, the pass's reads raise on a failed read where the guard
answers its caller's choice, and the list's notice reads the pass's own arguments."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.memory.app import link_suggestions
from server.observability import budget
from server.settings import settings
from tests.unit.budget_fake import spend_rows

PAIR = ("o", "n")
OP = link_suggestions.OPERATION


class _CH:
    def __init__(self, cap: float, ops: dict[str, float]) -> None:
        self.cap, self.ops = cap, ops

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return spend_rows(PAIR, params, policy={"daily_cost_cap_usd": self.cap}, ops=self.ops)


class _Boom:
    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("spend read")


def over(cap: float, ops: dict[str, float], **args: Any) -> bool:
    found = asyncio.run(budget.namespaces_over_share([PAIR], ch=_CH(cap, ops), **args))
    return found[PAIR]


@pytest.fixture(autouse=True)
def _defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "default_daily_cost_cap_usd", 0.0)
    monkeypatch.setattr(settings, "memory_link_suggestions_cap_share", 0.25)
    monkeypatch.setattr(settings, "memory_link_suggestions_fallback_cap_usd", 0.25)


def test_the_pass_stops_at_its_share() -> None:
    args = link_suggestions.cap_args()
    assert not over(1.0, {OP: 0.24}, **args)
    assert over(1.0, {OP: 0.25}, **args)


def test_suggestions_never_take_the_last_share_of_the_cap() -> None:
    """Fails when the pass spends once the namespace's other callers have spent all but its
    share of the cap, though the pass itself has spent nothing."""
    args = link_suggestions.cap_args()
    assert over(1.0, {"memory.ask": 0.75}, **args)
    assert not over(1.0, {"memory.ask": 0.74}, **args)


def test_callers_without_a_share_read_as_today() -> None:
    """Fails when a caller that names no reserve or fallback reads the cap otherwise: only
    the whole cap stops it, and an uncapped namespace never does."""

    def guard(cap: float, ops: dict[str, float], **args: Any) -> bool:
        found = asyncio.run(budget.namespaces_over_cap([PAIR], ch=_CH(cap, ops), **args))
        return found[PAIR]

    assert not guard(1.0, {"memory.ask": 0.49, OP: 0.5})
    assert guard(1.0, {"memory.ask": 1.0})
    assert not guard(0.0, {"memory.ask": 100.0})
    assert not guard(1.0, {"worker.conflict_resolver": 0.5, "memory.ask": 0.4},
                     operation="worker.conflict_resolver", share=0.6)  # fmt: skip


def test_a_failed_read_raises_for_the_pass_and_answers_the_guards_choice() -> None:
    """Fails when the pass's read takes a failed spend read as a reached cap, which would
    end its jobs, or when the guard stops answering its caller's choice."""
    with pytest.raises(ConnectionError):
        asyncio.run(budget.namespaces_over_share([PAIR], ch=_Boom(), **link_suggestions.cap_args()))
    for fail_open in (True, False):
        found = asyncio.run(budget.namespaces_over_cap([PAIR], ch=_Boom(), fail_open=fail_open))
        assert found == {PAIR: not fail_open}


def test_fallback_bounds_an_uncapped_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    args = link_suggestions.cap_args()
    assert over(0.0, {OP: 0.25}, **args)
    assert not over(0.0, {OP: 0.24, "memory.ask": 50.0}, **args)
    monkeypatch.setattr(settings, "memory_link_suggestions_fallback_cap_usd", 0.0)
    assert not over(0.0, {OP: 100.0}, **link_suggestions.cap_args())


def test_paused_reason_reads_the_same_args(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the list's notice reads other cap arguments than the pass, or a failed
    cost read pauses it."""
    seen: list[dict[str, Any]] = []
    answer = {"over": True}

    async def namespace_over_cap(org: str, namespace: str, **kw: Any) -> bool:
        seen.append(kw)
        return answer["over"]

    class _Switch:
        on_value = True

        async def on(self, org: str, namespace: str) -> bool:
            return self.on_value

    switch = _Switch()
    monkeypatch.setattr(budget, "namespace_over_cap", namespace_over_cap)
    monkeypatch.setattr(link_suggestions, "model_missing", lambda: None)
    monkeypatch.setattr(link_suggestions, "LINK_SUGGESTIONS", switch)
    monkeypatch.setattr(settings, "memory_link_suggestions_enabled", True)
    assert asyncio.run(link_suggestions.paused_reason(*PAIR)) == "cost_cap"
    # The guard's default: a failed read is under the cap.
    assert seen == [link_suggestions.cap_args()]
    answer["over"] = False
    assert asyncio.run(link_suggestions.paused_reason(*PAIR)) is None
    switch.on_value = False
    assert asyncio.run(link_suggestions.paused_reason(*PAIR)) == "off"
    switch.on_value = True
    monkeypatch.setattr(link_suggestions, "model_missing", lambda: "no key")
    assert asyncio.run(link_suggestions.paused_reason(*PAIR)) == "off"
    monkeypatch.setattr(link_suggestions, "model_missing", lambda: None)
    monkeypatch.setattr(settings, "memory_link_suggestions_enabled", False)
    assert asyncio.run(link_suggestions.paused_reason(*PAIR)) == "off"
