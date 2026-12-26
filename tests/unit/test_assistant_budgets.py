"""When an answer is asked to wrap up: the share of each hard budget its next step
crosses, and which budget names the wrap-up when several do."""

from __future__ import annotations

import pytest

from server.assistant.domain.budgets import Budget, Projection, time_spent, wrap_up_due

UNDER = Budget(0, 1, 100)
OVER = Budget(90, 1, 100)


def _projection(**over: Budget) -> Projection:
    budgets = dict.fromkeys(("steps", "tool_calls", "tokens", "context", "cost", "time"), UNDER)
    return Projection(**(budgets | over))


@pytest.mark.parametrize(("used", "crosses"), [(5, False), (6, True)])
def test_a_budget_crosses_once_its_next_step_passes_the_share(used: int, crosses: bool) -> None:
    # 8 calls at 0.8: the sixth call ends at 6, under 6.4; the seventh at 7 crosses.
    assert Budget(used, 1, 8).crosses(0.8) is crosses


def test_a_step_that_lands_on_the_share_does_not_cross() -> None:
    assert not Budget(7, 1, 10).crosses(0.8)
    assert Budget(7, 1.5, 10).crosses(0.8)


def test_what_is_left_before_the_share_is_reached() -> None:
    assert Budget(70, 5, 100).left(0.8) == pytest.approx(10)
    # Past the share nothing is left: a step that needs time has none.
    assert Budget(90, 0, 100).left(0.8) < 0
    assert not Budget(70, 10, 100).crosses(0.8) and Budget(70, 10.5, 100).crosses(0.8)


def test_an_answer_s_time_is_spent_from_its_start() -> None:
    # Cut at loop time 130 after 100 s, read at 100: 70 s are spent, its next step's 4 s next.
    assert time_spent(130.0, 100.0, 100.0, 4.0) == Budget(70.0, 4.0, 100.0)
    assert time_spent(130.0, 100.0, 100.0).left(0.8) == pytest.approx(10)


def test_a_zero_limit_never_crosses() -> None:
    """Its hard check refuses the step instead."""
    assert not Budget(5, 5, 0).crosses(0.5)
    assert wrap_up_due(_projection(cost=Budget(0.0, 0.0, 0.0)), 0.5) is None


def test_no_budget_near_its_share_asks_for_no_wrap_up() -> None:
    assert wrap_up_due(_projection(), 0.8) is None


@pytest.mark.parametrize(
    ("over", "trigger"),
    [
        ({"steps": OVER, "tool_calls": OVER, "time": OVER}, "steps"),
        ({"tool_calls": OVER, "tokens": OVER, "cost": OVER}, "tool_calls"),
        ({"tokens": OVER, "cost": OVER}, "tokens"),
        ({"context": OVER, "cost": OVER}, "tokens"),
        ({"cost": OVER, "time": OVER}, "cost"),
        ({"time": OVER}, "time"),
    ],
)
def test_the_first_budget_crossed_names_the_wrap_up(over: dict[str, Budget], trigger: str) -> None:
    """In the order steps, tool calls, tokens, the context bound (reported as tokens),
    cost, time."""
    assert wrap_up_due(_projection(**over), 0.8) == trigger


def test_the_share_moves_where_a_budget_crosses() -> None:
    near = _projection(tokens=Budget(55, 0, 100))
    assert wrap_up_due(near, 0.8) is None
    assert wrap_up_due(near, 0.5) == "tokens"


def test_time_crosses_on_the_elapsed_share_before_any_step_is_timed() -> None:
    """Before a step is timed the next one is taken to add nothing: only the time
    already spent crosses."""
    assert wrap_up_due(_projection(time=Budget(470, 0, 600)), 0.8) is None
    assert wrap_up_due(_projection(time=Budget(490, 0, 600)), 0.8) == "time"
    assert wrap_up_due(_projection(time=Budget(400, 90, 600)), 0.8) == "time"
