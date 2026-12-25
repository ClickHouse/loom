"""The assistant answers no audience yet: an ask under a narrowed reach, with an
audience-bound token, with an `X-Loom-Audience` header or by a bot that must name an
audience is refused 403 `assistant_audience_unsupported` before anything is spent, with
its own next step; an ask for the caller alone goes on to the existing checks."""

from __future__ import annotations

from typing import Any

import pytest

from server.assistant.app import runtime
from server.assistant.domain import outcomes
from server.auth import reach
from server.auth.bot_flags import BotFlags
from server.core.errors import AuthInsufficientError
from server.settings import settings
from tests.unit.principals import principal

ORG, NS = "acme", "team"


@pytest.fixture
def checked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def check(auth: Any, role: Any, org: str, namespace: str, **_: Any) -> None:
        seen.append(namespace)

    monkeypatch.setattr(settings, "assistant_enabled", True)
    monkeypatch.setattr(runtime, "check_authorized", check)
    return seen


def _asker(**fields: Any) -> Any:
    return principal("viewer", subject="alice", service_account=False, org=ORG, **fields)


def _group() -> reach.Reach:
    return reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))


async def _refused(auth: Any, header: str = "") -> AuthInsufficientError:
    with pytest.raises(AuthInsufficientError) as refused:
        await runtime.authorize(auth, ORG, NS, audience_header=header)
    return refused.value


async def test_every_form_of_an_audience_is_refused(checked: list[str]) -> None:
    with reach.bound(_group()):
        under_reach = await _refused(_asker())
    claimed = await _refused(_asker(aud_principal="group:g"))
    sent = await _refused(_asker(), header="group:g")
    # A bot that must name an audience reads content only under one, which the assistant
    # cannot keep to.
    flagged = await _refused(_asker(bot_flags=BotFlags(require_audience=True)))
    for refused in (under_reach, claimed, sent, flagged):
        assert refused.extra["reason"] == "assistant_audience_unsupported"
        assert refused.status_code == 403
    assert checked == [], "refused before the caller's read is checked"


async def test_an_ask_for_the_caller_alone_goes_on(checked: list[str]) -> None:
    await runtime.authorize(_asker(), ORG, NS)
    with reach.bound(reach.Reach(org=ORG)):
        await runtime.authorize(_asker(), ORG, NS)
    own = reach.Reach(
        org=ORG, person="alice", audience=reach.Audience("user", name="alice", sent="user:alice")
    )
    with reach.bound(own):
        await runtime.authorize(_asker(), ORG, NS, audience_header="  ")
    assert checked == [NS, NS, NS]


def test_the_refusal_names_its_own_next_step() -> None:
    row = outcomes.outcome_row("AUTH_INSUFFICIENT", "assistant_audience_unsupported")
    assert (row.outcome, row.retry_helps, row.category) == (
        "misconfigured",
        False,
        "configuration",
    )
    assert "assistant_audience" in row.next_step
    assert "assistant_audience_unsupported" in outcomes.REASONS
