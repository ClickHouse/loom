"""How near an answer is to its hard budgets: what each budget holds after the answer's
next step, and the first one that step takes past the share at which the answer is asked
to finish from the evidence it holds. The hard budgets stay the backstop: a step that
does not fit still ends the answer. Pure: the app fills the projection
(docs/architecture/assistant.md#wrap-up)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

WrapTrigger = Literal["steps", "tool_calls", "tokens", "cost", "time"]

# The user message that asks the model to finish, sent once per answer.
WRAP_UP_MESSAGE: Final = "Answer now from the evidence you hold and say what you did not check."
# The tool result of a call the model asks for once the answer is wrapping up.
WRAPPED_UP_CODE: Final = "WRAPPED_UP"
WRAPPED_UP_TEXT: Final = "This answer is wrapping up: answer from the evidence you hold."
# Model turns whose calls were refused after the wrap-up before the next turn is sent with
# tools switched off; the tool list itself is never changed.
TOOLS_OFF_AFTER: Final = 2  # not a setting: the step and tool budgets still end the answer


@dataclass(frozen=True)
class Budget:
    """One hard budget: what the answer used, what its next step adds, and its limit."""

    used: float
    next: float
    limit: float

    def crosses(self, share: float) -> bool:
        """Whether the next step takes the budget past `share` of its limit. A zero limit
        never crosses: its hard check refuses the step."""
        return self.limit > 0 and self.used + self.next > share * self.limit


@dataclass(frozen=True)
class Projection:
    """Each hard budget of an answer before its next model turn."""

    steps: Budget
    tool_calls: Budget
    tokens: Budget
    # The request's own size against the context bound, reported as `tokens`.
    context: Budget
    cost: Budget
    time: Budget


def wrap_up_due(p: Projection, share: float) -> WrapTrigger | None:
    """The first budget whose next step crosses `share` of its limit, in the order steps,
    tool calls, tokens (then the context bound, also `tokens`), cost, time; None when the
    step fits under every one."""
    order: tuple[tuple[WrapTrigger, Budget], ...] = (
        ("steps", p.steps),
        ("tool_calls", p.tool_calls),
        ("tokens", p.tokens),
        ("tokens", p.context),
        ("cost", p.cost),
        ("time", p.time),
    )
    return next((trigger for trigger, budget in order if budget.crosses(share)), None)


def call_crosses(used: int, limit: int, share: float) -> bool:
    """Whether one more tool call takes `used` calls past `share` of `limit`."""
    return used + 1 > share * limit


__all__ = [
    "TOOLS_OFF_AFTER",
    "WRAPPED_UP_CODE",
    "WRAPPED_UP_TEXT",
    "WRAP_UP_MESSAGE",
    "Budget",
    "Projection",
    "WrapTrigger",
    "call_crosses",
    "wrap_up_due",
]
