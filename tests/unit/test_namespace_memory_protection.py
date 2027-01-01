"""Turning a namespace's `memory_protection` on and off: a person does it on their own
call, on waits until every replica keeps the rule, and a register that leaves it out keeps
the stored value. A start without sign-in names the namespaces whose rule keeps nothing, and
only an administrator is answered how many memories it covers."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from server import boot
from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError, OverloadedError, ValidationError
from server.core.governance_fields import WRITER_PROPOSALS_MIGRATION
from server.identity.api.models import NamespaceGetInput, NamespaceRegisterInput
from server.identity.api.ops_namespace import namespace_register
from server.identity.app import namespace as h
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.knowledge.api.models_anchors import DocumentRulesOut
from server.memory.domain.protection import MEMORY_PROTECTION_MIGRATION
from server.memory.domain.review_policy import NamespaceRules
from server.memory.store import protected_reads
from server.observability import audit, invocation
from tests.unit.namespace_get_fake import registry_row
from tests.unit.test_memory_verify import _token
from tests.unit.test_namespace_register_preserve import _CH, _existing, _row
from tests.unit.test_review_policy import ALICE, _caller

RULE = next(rule for rule in h.PERSON_RULES if rule.column == "memory_protection")
WRITERS = next(rule for rule in h.PERSON_RULES if rule.column == "writer_proposals")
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
        await h.admit_person_rule("o", RULE, after, _CH({}))
    with pytest.raises(refusal, match="change whether writers must submit proposals"):
        await h.admit_person_rule("o", WRITERS, "required" if after else "", _CH({}))
    assert asked == []


def test_mcp_refuses_the_field() -> None:
    assert namespace_register.person_fields is not None
    sent = NamespaceRegisterInput(
        org="o", namespace="n", owner_email="o@x", memory_protection="off"
    )
    assert "memory_protection" in namespace_register.person_fields(sent)
    sent = NamespaceRegisterInput(org="o", namespace="n", owner_email="o@x", writer_proposals="off")
    assert "writer_proposals" in namespace_register.person_fields(sent)


async def test_writer_proposals_wait_until_every_replica_can_enforce_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _caller(monkeypatch, PERSON, fleet=False)
    with pytest.raises(OverloadedError) as refused:
        await h.admit_person_rule("o", WRITERS, "required", _CH({}))
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert await h.admit_person_rule("o", WRITERS, "", _CH({})) == ALICE
    assert asked == [WRITER_PROPOSALS_MIGRATION]
    _caller(monkeypatch, PERSON, sign_in_required=False)
    with pytest.raises(ValidationError, match="writer proposals cannot be required"):
        await h.admit_person_rule("o", WRITERS, "required", _CH({}))


async def test_on_waits_for_the_fleet_and_off_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _caller(monkeypatch, PERSON, fleet=False)
    with pytest.raises(OverloadedError) as refused:
        await h.admit_person_rule("o", RULE, "people", _CH({}))
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert asked == [MEMORY_PROTECTION_MIGRATION]
    assert await h.admit_person_rule("o", RULE, "", _CH({})) == ALICE
    assert asked == [MEMORY_PROTECTION_MIGRATION]
    _caller(monkeypatch, PERSON, sign_in_required=False)
    with pytest.raises(ValidationError, match="so memories cannot be protected"):
        await h.admit_person_rule("o", RULE, "people", _CH({}))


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


async def test_a_change_marks_rows_at_once_on_the_replica_that_stored_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = {"n": NamespaceRules("", "people")}
    changed_midway = False

    async def read(*_: Any, **__: Any) -> dict[str, NamespaceRules]:
        found = dict(stored)
        if changed_midway:
            stored["n"] = NamespaceRules("", "people")
            h._forget_cached_settings("o", "n")
        return found

    monkeypatch.setattr(protected_reads.review_gate, "read", read)
    assert await protected_reads.guarded("o", {"n"}) == {"n"}
    stored["n"] = NamespaceRules()
    assert await protected_reads.guarded("o", {"n"}) == {"n"}
    h._forget_cached_settings("o", "n")
    # A read under way during the next change answers what it saw and keeps none of it.
    changed_midway = True
    assert await protected_reads.guarded("o", {"n"}) == set()
    assert await protected_reads.guarded("o", {"n"}) == {"n"}


async def test_a_start_without_sign_in_names_ten_namespaces_whose_rule_rests(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    found = [f"o/n{i:02}" for i in range(12)]

    async def with_rule(limit: int) -> list[str]:
        return found[:limit]

    monkeypatch.setattr(protected_reads, "namespaces_with_rule", with_rule)
    await boot._warn_of_resting_protection()
    [said] = caplog.messages
    assert f"keeps nothing in {', '.join(found[:10])} and more: " in said


async def test_a_start_goes_on_when_the_rules_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def down(_limit: int) -> list[str]:
        raise ConnectionError("no store")

    monkeypatch.setattr(protected_reads, "namespaces_with_rule", down)
    await boot._warn_of_resting_protection()
    assert caplog.messages == ["memory protection not read at start: ConnectionError"]


@pytest.mark.parametrize("admin", [True, False], ids=["admin", "viewer"])
async def test_only_an_administrator_is_answered_the_counts(
    monkeypatch: pytest.MonkeyPatch, admin: bool
) -> None:
    asked: list[str] = []

    async def counts(_ch: Any, _org: str, namespace: str) -> tuple[int, int]:
        asked.append(namespace)
        return 2, 1

    async def administers(*_: Any) -> bool:
        return admin

    async def no_types(*_: Any) -> list[Any]:
        return []

    async def no_guides(*_: Any) -> dict[str, Any]:
        return {}

    async def no_rules(_org: str, namespace: str) -> DocumentRulesOut:
        return DocumentRulesOut(namespace=namespace)

    _caller(monkeypatch, PERSON)
    monkeypatch.setattr(protected_reads, "counts", counts)
    monkeypatch.setattr(h, "_caller_administers", administers)
    monkeypatch.setattr(h, "get_client", lambda: _CH(registry_row()))
    monkeypatch.setattr("server.memory.app.namespace_types.list_type_configs", no_types)
    monkeypatch.setattr(h.namespace_guides, "summaries", no_guides)
    monkeypatch.setattr(h.document_rules, "served_of", no_rules)
    get = NamespaceGetInput(org="o", namespace=f"counted-{admin}", protected_counts=True)
    out = await h.handle_namespace_get(get)
    answered = out.protected_counts and (out.protected_counts.pinned, out.protected_counts.verified)
    assert (answered, asked) == (((2, 1), [get.namespace]) if admin else (None, []))
