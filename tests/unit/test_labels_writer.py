"""The writer rule and run family of each token shape (`server.memory.domain.labels`)."""

from __future__ import annotations

import pytest

from server.memory.domain.labels import (
    Claims,
    bot_name_of,
    principal_of,
    run_key,
    token_run_key,
    writer_of,
)

# (claims, rule, kind, family, delegator)
CASES = [
    pytest.param(
        Claims("ana@example.com", token_id="t2", act="sa:app", credential_kind="public_client"),
        "person",
        "public_client",
        "ana@example.com",
        "ana@example.com",
        id="public client act",
    ),
    pytest.param(
        Claims("ana@example.com", token_id="t3", act="sa:helper"),
        "bot",
        "registered_bot",
        "sa:helper",
        "ana@example.com",
        id="bot delegated by a person",
    ),
    pytest.param(
        Claims("ana@example.com", token_id="t4", impersonated_by="sa:gateway"),
        "bot",
        "registered_bot",
        "sa:gateway",
        "ana@example.com",
        id="impersonated_by",
    ),
    pytest.param(
        Claims(
            "sa:ana-a1b2c3",
            token_id="t5",
            is_service_account=True,
            creator="ana@example.com",
            reads_as_creator=True,
        ),
        "person",
        "personal_agent",
        "sa:ana-a1b2c3",
        "",
        id="personal token",
    ),
    pytest.param(
        Claims("sa:ci", token_id="t6", is_service_account=True, bot_flagged=True),
        "bot",
        "registered_bot",
        "sa:ci",
        "",
        id="service account with bot flags",
    ),
    pytest.param(
        Claims("sa:ci", token_id="t7", is_service_account=True),
        "bot",
        "service_account",
        "sa:ci",
        "",
        id="service account without bot flags",
    ),
    pytest.param(
        Claims("ana@example.com", token_id="t8", person="ana@example.com"),
        "person",
        "person",
        "ana@example.com",
        "",
        id="sign-in person",
    ),
    pytest.param(
        Claims("bo@example.com", token_id="t9", person="bo@example.com"),
        "person",
        "person",
        "bo@example.com",
        "",
        id="user-token mint",
    ),
    pytest.param(
        Claims("ingest-job", token_id="t10"),
        "bot",
        "minted",
        "ingest-job",
        "",
        id="flat mint",
    ),
]


@pytest.mark.parametrize(("claims", "rule", "kind", "family", "delegator"), CASES)
def test_each_claim_shape_has_its_rule_family_and_delegator(
    claims: Claims, rule: str, kind: str, family: str, delegator: str
) -> None:
    assert writer_of(claims) == (rule, kind)
    p = principal_of(claims)
    assert p is not None
    assert (p.rule, p.kind, p.family, p.delegator) == (rule, kind, family, delegator)
    assert p.token_id == claims.token_id
    assert p.principal_set == f"{claims.subject}|{claims.act}|{claims.impersonated_by}"


def test_auth_off_is_one_person_with_no_family() -> None:
    assert writer_of(None) == ("person", "person")
    assert principal_of(None) is None


def test_a_bot_family_names_its_bot_and_a_person_family_none() -> None:
    bot = principal_of(Claims("sa:helper:agent-7", is_service_account=True))
    person = principal_of(Claims("ana@example.com", person="ana@example.com"))
    assert bot is not None and bot.bot_name == "helper"
    assert person is not None and person.bot_name == ""


def test_run_keys() -> None:
    p = principal_of(Claims("ana@example.com", token_id="j1", act="sa:helper"))
    assert p is not None
    assert run_key("r1") == "run:r1"
    assert token_run_key(p, "") == "tok:j1:ana@example.com:"
    assert token_run_key(p, "group:eng") == "tok:j1:ana@example.com:group:eng"


@pytest.mark.parametrize(
    ("family", "name"),
    [("sa:helper", "helper"), ("sa:helper:triage", "helper"), ("ana@example.com", ""), ("", "")],
)
def test_a_family_names_its_bot(family: str, name: str) -> None:
    assert bot_name_of(family) == name
