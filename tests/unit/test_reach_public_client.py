# ruff: noqa: F811 — the fixture is imported and named in signatures
"""A public client on a person's device reads for that person alone: a content read under
a person audience naming anyone else is refused `audience_not_permitted`, from the bot's
row, while its own person, a group, everyone, public and no audience narrow it as any
caller's. A confidential bot's delegation and a trusted caller are not affected."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import bot_flags
from server.auth.bot_flags import BotFlags
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from tests.unit.test_reach_audience import _resolve, members  # noqa: F401 — the fixture

PUBLIC_CLIENT = BotFlags(public_client=True, client_id_url="https://notes.example.com/c.json")
BOB = {"subject": "bob@example.com", "service_account": False}


@pytest.fixture
def row(monkeypatch: pytest.MonkeyPatch, members: dict[str, Any]) -> AsyncMock:
    """The bot `notes`' row: a public client's; alice is a person of the org too, and
    bob's address is his."""
    members["owners"].update({"alice": "alice", "bob@example.com": "bob"})
    read = AsyncMock(return_value=PUBLIC_CLIENT)
    monkeypatch.setattr(bot_flags, "for_subject", read)
    return read


def test_a_public_client_reads_for_no_other_person(row: AsyncMock) -> None:
    with pytest.raises(AuthInsufficientError) as refused:
        _resolve("user:alice", act="sa:notes", **BOB)
    assert refused.value.status_code == 403
    assert refused.value.extra["reason"] == "audience_not_permitted"
    assert "reads only for the person who signed in to it" in str(refused.value)
    row.assert_awaited_once_with("acme", "notes")


@pytest.mark.parametrize("audience", [None, "user:bob", "User:Bob@Example.com"])
def test_a_public_client_reads_for_its_own_person_with_no_row_read(
    row: AsyncMock, audience: str | None
) -> None:
    resolved = _resolve(audience, act="sa:notes", **BOB)
    assert (resolved.mode, resolved.narrowed) == ("delegated", False)
    row.assert_not_awaited()


@pytest.mark.parametrize("audience", ["group:g", "everyone", "public"])
def test_a_public_clients_shared_audiences_narrow_it_as_any_callers(
    row: AsyncMock, audience: str
) -> None:
    resolved = _resolve(audience, act="sa:notes", **BOB)
    assert resolved.narrowed and resolved.audience.kind != "user"
    row.assert_not_awaited()


def test_a_confidential_bots_delegation_reads_for_another_person_narrowed(
    row: AsyncMock,
) -> None:
    row.return_value = bot_flags.NO_FLAGS
    resolved = _resolve("user:alice", act="sa:helper", **BOB)
    assert (resolved.audience.wire(), resolved.narrowed) == ("user:alice", True)


def test_a_trusted_caller_acting_for_a_person_reads_no_bot_row(row: AsyncMock) -> None:
    resolved = _resolve(
        "user:alice", impersonated_by="sa:notes", bot_flags=BotFlags(acting_for="strict"), **BOB
    )
    assert resolved.mode == "strict" and resolved.narrowed
    row.assert_not_awaited()


def test_an_unread_bot_row_refuses_the_read(row: AsyncMock) -> None:
    row.side_effect = BackendUnavailableError("registry away", operation="bots")
    with pytest.raises(BackendUnavailableError):
        _resolve("user:alice", act="sa:notes", **BOB)
