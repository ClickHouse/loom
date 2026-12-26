"""The bot behind a call (`server.auth.agents.bot_of`) is the one principal a bot's quota,
its ledger rows and its read receipts key on, whatever the call reads as. One subject names
its bot through `server.core.principals.bot_of`: the bot's own, or one of its agents'."""

from __future__ import annotations

import dataclasses

import pytest

from server.auth import agents
from server.auth.jwt import AuthInfo
from server.core import principals
from tests.unit.bot_auth_shapes import auth_shapes, person


@pytest.mark.parametrize("shape", ["own", "agent", "acting_for", "delegation"])
def test_every_shape_of_a_bot_call_names_the_bot(shape: str) -> None:
    assert agents.bot_of(auth_shapes("b1")[shape]) == "b1"


def test_no_bot_is_behind_a_person_a_trusted_caller_acting_as_itself_or_no_token() -> None:
    gateway = dataclasses.replace(person(), impersonated_by="svc:gw")
    assert agents.bot_of(person()) == ""
    assert agents.bot_of(gateway) == ""
    assert agents.bot_of(None) == ""


def test_the_token_subject_wins_over_the_principal_it_acts_for() -> None:
    """A bot acting for another bot's person is the calling bot's call."""
    auth: AuthInfo = dataclasses.replace(auth_shapes("b1")["own"], act="sa:b2")
    assert agents.bot_of(auth) == "b1"


@pytest.mark.parametrize(
    ("subject", "name"),
    [("sa:helper", "helper"), ("sa:helper:triage", "helper"), ("ana@example.com", ""), ("", "")],
)
def test_a_subject_names_its_bot(subject: str, name: str) -> None:
    assert principals.bot_of(subject) == name


@pytest.mark.parametrize(
    ("auth", "bearer"),
    [
        (auth_shapes("b1")["acting_for"], True),
        (auth_shapes("b1")["own"], False),
        (auth_shapes("b1")["delegation"], False),
        (dataclasses.replace(auth_shapes("b1")["own"], impersonated_by="sa:b2"), False),
        (dataclasses.replace(person(), impersonated_by="svc:gw"), False),
        (person(), False),
    ],
)
def test_the_bot_is_the_bearers_only_for_a_bot_acting_for_no_service_account(
    auth: AuthInfo, bearer: bool
) -> None:
    """Fails when a bearer the receipts do not name as the bot reads as named: a bot acting
    for another bot is the subject's call, and a trusted caller that is no bot names none."""
    assert agents.bot_is_bearer(auth) is bearer


@pytest.mark.parametrize(
    ("shape", "op", "traffic_class", "admitted"),
    [
        ("person", "memory.get", "", True),
        ("person", "memory.get", "interactive", True),
        ("person", "memory.get", "bench", False),
        ("person", "memory.set", "", False),
        ("own", "memory.get", "", False),
        ("acting_for", "memory.get", "", False),
        ("delegation", "memory.get", "", False),
    ],
)
def test_a_person_read_is_a_persons_own_interactive_read(
    shape: str, op: str, traffic_class: str, admitted: bool
) -> None:
    auth = person() if shape == "person" else auth_shapes("b1")[shape]
    assert agents.person_read(op, auth, traffic_class) is admitted


def test_an_unknown_op_or_no_token_is_no_person_read() -> None:
    assert agents.person_read("no.such_op", person(), "") is False
    assert agents.person_read("memory.get", None, "") is False
