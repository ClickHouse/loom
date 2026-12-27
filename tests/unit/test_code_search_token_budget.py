"""Code search has no token cap unless the deployment or request supplies one."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from server.code.api.models_search import CodeSearchInput
from server.code.app.search.shared import page_plan
from server.code.domain.units import (
    CodeUnit,
    budget_units,
    estimate_unit_tokens,
    remaining_token_budget,
)
from server.settings import Settings, settings
from server.transport.mcp_defaults import mcp_default_arguments


def test_unlimited_keeps_every_whole_body_and_counts_tokens() -> None:
    units = [CodeUnit(unit_id=str(i), path=f"src/{i}.py", body="x " * 20000) for i in range(5)]
    served, used = budget_units(units, 0)
    assert served == units and all(not u.elided for u in served)
    assert used == sum(estimate_unit_tokens(u) for u in units)
    assert used > 12000


def test_unlimited_still_honours_bodyless_mode() -> None:
    units = [CodeUnit(path=f"src/{i}.py", body="x " * 20000) for i in range(25)]
    served, used = budget_units(units, 0, bodies="none")
    assert len(served) == len(units)
    assert all(u.elided and u.body == "" for u in served)
    assert used == sum(estimate_unit_tokens(u) for u in served)


def test_bodyless_cards_reserve_their_actual_source_pointer() -> None:
    path = "nested/" * 150 + "module.py"
    unit = CodeUnit(
        path=path,
        symbol="make_url",
        elided=True,
        granularity="card",
        next=f"Read {path} offset=10 limit=2",
    )
    cost = estimate_unit_tokens(unit)
    served, used = budget_units([unit], cost - 1)
    assert not served and used == 0
    served, used = budget_units([unit], cost)
    assert served == [unit] and used == cost


def test_fanout_uses_the_same_unlimited_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.search_fanout import budget

    monkeypatch.setattr(settings, "code_search_token_budget", 0)
    units = [CodeUnit(path=f"src/{i}.py", body="x " * 20000) for i in range(5)]
    served, used = budget(units, CodeSearchInput(query="retry transport", bodies="auto"))
    assert served == units and used > 12000
    monkeypatch.setattr(settings, "code_search_token_budget", 500)
    served, used = budget(units, CodeSearchInput(query="retry transport", bodies="auto"))
    assert used <= 500 and all(u.elided for u in served)


@pytest.mark.parametrize("overhead", [0, 300, 5000])
def test_overhead_preserves_unlimited_and_never_turns_finite_into_unlimited(overhead: int) -> None:
    assert remaining_token_budget(0, overhead) == 0
    assert remaining_token_budget(300, overhead) == max(1, 300 - overhead)


def test_environment_budget_applies_to_http_and_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_CODE_SEARCH_TOKEN_BUDGET", "20000")
    configured = Settings()
    assert configured.code_search_token_budget == 20000
    monkeypatch.setattr(settings, "code_search_token_budget", configured.code_search_token_budget)
    for args in ({"query": "how are requests retried"}, {"query": "RetryHandler::run"}):
        for supplied in (args, mcp_default_arguments("code.search", args)):
            assert page_plan(CodeSearchInput.model_validate(supplied)).token_budget == 20000
    assert page_plan(CodeSearchInput(query="retry", token_budget=0)).token_budget == 0
    assert page_plan(CodeSearchInput(query="retry", token_budget=500)).token_budget == 500


def test_default_is_unlimited_and_negative_budgets_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LOOM_CODE_SEARCH_TOKEN_BUDGET", raising=False)
    assert Settings().code_search_token_budget == 0
    with pytest.raises(ValidationError):
        CodeSearchInput(query="retry", token_budget=-1)
    monkeypatch.setenv("LOOM_CODE_SEARCH_TOKEN_BUDGET", "-1")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize("budget,annotate", [(0, True), (300, False), (539, False), (540, True)])
def test_annotations_leave_room_for_results(
    monkeypatch: pytest.MonkeyPatch, budget: int, annotate: bool
) -> None:
    monkeypatch.setattr(settings, "code_risk_annotations", True)
    plan = page_plan(CodeSearchInput(query="retry transport", top_k=5, token_budget=budget))
    assert plan.annotate is annotate
    assert bool(plan.reserve) is annotate


@pytest.mark.parametrize("budget", [0, 600])
def test_card_requests_never_price_discarded_source(
    monkeypatch: pytest.MonkeyPatch, budget: int
) -> None:
    from server.code.domain import units as pricing

    estimates: list[CodeUnit] = []

    def estimate(unit: CodeUnit) -> int:
        estimates.append(unit)
        return estimate_unit_tokens(unit)

    monkeypatch.setattr(pricing, "estimate_unit_tokens", estimate)
    chunk = CodeUnit(path="src/parser.py", body="def parse():\n    return 5\n")
    symbol = CodeUnit(path="src/errors.py", symbol="ParseError", kind="symbol")
    served, used = budget_units([chunk, symbol], budget, bodies="none")
    assert served[0].elided and served[0].next
    assert served[1] is symbol and not symbol.elided
    assert estimates == served
    assert used == sum(estimate_unit_tokens(unit) for unit in served)


def test_reservation_stops_at_first_card_that_does_not_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.domain import units as pricing

    first = CodeUnit(path="first.py")
    second = CodeUnit(path="second.py", symbol="LongName" * 40, body="x")
    tail = CodeUnit(path="third.py", body="print(1)")
    opened: list[str] = []

    def estimate(unit: CodeUnit) -> int:
        opened.append(unit.path)
        return estimate_unit_tokens(unit)

    monkeypatch.setattr(pricing, "estimate_unit_tokens", estimate)
    budget = estimate_unit_tokens(first) + estimate_unit_tokens(tail)
    served, used = budget_units([first, second, tail], budget)
    assert served == [first] and used == estimate_unit_tokens(first)
    assert opened == ["first.py", "second.py"]


def test_shorter_body_can_replace_a_reserved_card_and_pay_for_another() -> None:
    first = CodeUnit(path="a.py", body="x")
    second = CodeUnit(path="b.py", body="y" * 300)
    chunks = [first, second]
    cards, reserved = budget_units(chunks, 0, bodies="none")
    full = sum(estimate_unit_tokens(unit) for unit in chunks)
    assert reserved < full
    assert estimate_unit_tokens(first) < estimate_unit_tokens(cards[0])
    assert budget_units(chunks, full)[0] == chunks
    served, used = budget_units(chunks, full - 1)
    assert served == [first, cards[1]]
    assert used == sum(estimate_unit_tokens(unit) for unit in served)


def test_card_budget_rejects_oversized_source_after_trimming_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.domain import units as pricing

    # The second body fits once its repeated context is removed.
    source = 'def parse():\n    """' + "ab " * 700 + '"""\n'
    small = CodeUnit(
        path="parse.py",
        kind="function",
        start_line=8,
        end_line=9,
        body="ab " * 700 + "\n" + source,
    )
    large = CodeUnit(path="schema.sql", body="SELECT 1;\n" * 4000)
    large_card = budget_units([large], 0, bodies="none")[0][0]
    trimmed = small.model_copy(update={"body": source})
    budget = estimate_unit_tokens(trimmed) + estimate_unit_tokens(large_card)

    def estimate(unit: CodeUnit) -> int:
        assert unit is not large
        return estimate_unit_tokens(unit)

    monkeypatch.setattr(pricing, "estimate_unit_tokens", estimate)
    assert budget_units([large, small], budget) == ([large_card, trimmed], budget)


def test_large_valid_budget_stays_an_integer() -> None:
    request = CodeSearchInput(query="find parser", token_budget=10**309, bodies="auto")
    unit = CodeUnit(path="src/parser.py", body="def parse(): pass")
    budget = page_plan(request).token_budget
    assert budget_units([unit], budget) == ([unit], estimate_unit_tokens(unit))
