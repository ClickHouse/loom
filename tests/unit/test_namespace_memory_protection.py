"""Turning a namespace's `memory_protection` on and off: a person does it on their own
call, on waits until every replica keeps the rule, and a register that leaves it out keeps
the stored value."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError, OverloadedError, ValidationError
from server.identity.api.models import NamespaceRegisterInput
from server.identity.api.ops_namespace import namespace_register
from server.identity.app import namespace as h
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.memory.domain.protection import MEMORY_PROTECTION_MIGRATION
from server.observability import audit, invocation
from tests.unit.test_memory_verify import _token
from tests.unit.test_namespace_register_preserve import _CH, _existing, _row
from tests.unit.test_review_policy import ALICE, _caller

(_, RULE) = h.PERSON_RULES
PERSON = _token("alice")
# A token alice made for an agent: a person's, and not her own call.
HANDED_ON = dataclasses.replace(PERSON, creator="alice")


@pytest.fixture(autouse=True)
def over_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(invocation, "call_transport", lambda: "http")


@pytest.mark.parametrize("after", ["people", ""], ids=["on", "off"])
@pytest.mark.parametrize(
    ("caller", "transport", "refusal"),
    [
        (_token("bot", sa=True), "http", AuthInsufficientError),
        (HANDED_ON, "http", AuthInsufficientError),
        (PERSON, "mcp", AuthInsufficientError),
        (None, "http", ValidationError),
    ],
    ids=["service-account", "handed-on-token", "over-mcp", "signed-out"],
)
async def test_only_a_person_changes_it(
    monkeypatch: pytest.MonkeyPatch,
    after: str,
    caller: AuthInfo | None,
    transport: str,
    refusal: type[Exception],
) -> None:
    asked = _caller(monkeypatch, caller)
    monkeypatch.setattr(invocation, "call_transport", lambda: transport)
    with pytest.raises(refusal, match="change whether memories are protected"):
        await h.admit_person_rule(RULE, after, _CH({}))
    assert asked == []


def test_mcp_refuses_the_field() -> None:
    assert namespace_register.person_fields is not None
    sent = NamespaceRegisterInput(
        org="o", namespace="n", owner_email="o@x", memory_protection="off"
    )
    assert "memory_protection" in namespace_register.person_fields(sent)


async def test_on_waits_for_the_fleet_and_off_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _caller(monkeypatch, PERSON, fleet=False)
    with pytest.raises(OverloadedError) as refused:
        await h.admit_person_rule(RULE, "people", _CH({}))
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert asked == [MEMORY_PROTECTION_MIGRATION]
    assert await h.admit_person_rule(RULE, "", _CH({})) == ALICE
    assert asked == [MEMORY_PROTECTION_MIGRATION]
    _caller(monkeypatch, PERSON, sign_in_required=False)
    with pytest.raises(ValidationError, match="so memories cannot be protected"):
        await h.admit_person_rule(RULE, "people", _CH({}))


@pytest.mark.parametrize(
    ("stored", "sent", "kept"),
    [
        ("people", {}, "people"),
        ("a-later-word", {}, "a-later-word"),
        ("people", {"memory_protection": "off"}, ""),
        ("", {"memory_protection": "people"}, "people"),
    ],
)
def test_left_out_keeps_the_value(stored: str, sent: dict[str, Any], kept: str) -> None:
    assert _row(_existing(memory_protection=stored), **sent)["memory_protection"] == kept


async def test_a_change_is_answered_and_audited_with_both_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    changes: list[tuple[str, str, Any]] = []

    async def emit(kind: str, *, actor: str, subject: Any, **_: Any) -> None:
        changes.append((kind, actor, subject))

    _caller(monkeypatch, PERSON)
    stored = _existing(owner_email="alice", tags=[AUTO_REGISTER_TAG], review_policy="independent")
    monkeypatch.setattr(h, "get_client", lambda: _CH(stored))
    monkeypatch.setattr(audit, "emit", emit)
    register = NamespaceRegisterInput(
        org="o",
        namespace="n",
        owner_email="alice",
        tags=[AUTO_REGISTER_TAG],
        memory_protection="people",
    )
    out = await h.handle_namespace_register(register)
    assert (out.memory_protection, out.review_policy) == ("people", "independent")
    ours = [
        c for c in changes if c[0] in ("namespace.memory_protection", "namespace.review_policy")
    ]
    assert ours == [("namespace.memory_protection", ALICE, {"from": "off", "to": "people"})]
