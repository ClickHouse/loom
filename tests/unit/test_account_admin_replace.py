"""A bot's replace through `account_admin.create_bot`, the one path the admin route and
`loom bot create` share: it is the only way a bot's flags and attributes change, it ends
the bot's earlier tokens, and one that would leave unset a flag or attribute the saved bot
carries is refused unless it clears them on purpose. A narrowing flag waits until every
replica enforces it."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import bot_flags, machines, revocation
from server.identity.app import account_admin
from server.identity.store import namespaces

_LATER = "(this release cannot set it; set it from a later one)"
_URI = "https://bot.example.com/back"


class _Store:
    """The bot rows `create_bot` reads and saves, and the subjects whose tokens it ended."""

    def __init__(self) -> None:
        self.rows: dict[str, machines.Machine] = {}
        self.saves: list[machines.Machine] = []
        self.ended: list[tuple[str, str]] = []

    async def get(self, name: str, *, active_only: bool = True) -> machines.Machine | None:
        return self.rows.get(name)

    async def save(self, m: machines.Machine, *, by: str, active: bool = True) -> None:
        self.saves.append(m)
        self.rows[m["name"]] = m

    async def end_tokens(self, subject: str, *, by: str, reason: str) -> None:
        self.ended.append((subject, reason))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    fake = _Store()

    async def enforced() -> str:
        return "enforced"

    monkeypatch.setattr(machines, "get", fake.get)
    monkeypatch.setattr(machines, "save", fake.save)
    monkeypatch.setattr(machines, "listed", AsyncMock(return_value=[]))  # no other trust
    monkeypatch.setattr(account_admin, "end_tokens", fake.end_tokens)
    monkeypatch.setattr(bot_flags, "state", enforced)
    monkeypatch.setattr(namespaces, "is_active", AsyncMock(return_value=True))
    monkeypatch.setattr(revocation, "revoked_outright", AsyncMock(return_value=False))
    monkeypatch.setattr(account_admin.audit, "emit", AsyncMock(return_value=""))
    return fake


# A CI trust: a bot that needs no key to be registered.
_TRUST: dict[str, Any] = {
    "issuer": "https://ci.example.com",
    "audience": "loom",
    "claims": ["repository=acme/app"],
}


def _bot(**flags: Any) -> machines.Machine:
    return account_admin.bot_from(
        name="triage", org="acme", namespace_roles=["team=viewer"], **_TRUST, **flags
    )


@pytest.fixture
def consenting(store: _Store) -> machines.Machine:
    """A saved bot whose row carries attributes this release does not set."""
    saved: machines.Machine = {**_bot(), "delegation": "consented", "redirect_uris": [_URI]}
    store.rows["triage"] = saved
    return saved


async def test_a_replace_that_names_neither_attribute_saves_nothing(
    store: _Store, consenting: machines.Machine
) -> None:
    with pytest.raises(ValueError) as e:
        await account_admin.create_bot(_bot(), by="ops", replace=True)
    assert str(e.value) == (
        f"replacing bot 'triage' would drop --delegation consented {_LATER}, "
        f"--redirect-uri {_URI} {_LATER}; pass them again, or clear_flags (--clear-flags) "
        "to drop them"
    )
    assert store.saves == [] and store.ended == []


async def test_a_replace_that_clears_them_ends_the_earlier_tokens(
    store: _Store, consenting: machines.Machine
) -> None:
    replaced = await account_admin.create_bot(_bot(), by="ops", replace=True, clear_flags=True)
    assert replaced == consenting
    [saved] = store.saves
    assert (saved["delegation"], saved["redirect_uris"]) == ("", [])
    assert store.ended == [("sa:triage", "bot replaced")]


async def test_a_replace_that_keeps_every_flag_needs_no_clearing(store: _Store) -> None:
    store.rows["triage"] = _bot(grants_only=True, grants_only_max_role="writer")
    replaced = await account_admin.create_bot(
        _bot(grants_only=True, grants_only_max_role="writer"), by="ops", replace=True
    )
    assert replaced is not None and store.ended == [("sa:triage", "bot replaced")]
    assert bot_flags.from_row(store.saves[0]).grants_only_max_role.name == "WRITER"


async def test_a_new_name_replaces_no_bot(store: _Store) -> None:
    assert await account_admin.create_bot(_bot(read_only=True), by="ops", replace=True) is None
    assert store.saves[0]["read_only"] is True and store.ended == []


@pytest.mark.parametrize(
    "flags", [{"read_only": True}, {"grants_only": True}, {"acting_for": "strict"}]
)
async def test_a_narrowing_flag_waits_for_every_replica(
    monkeypatch: pytest.MonkeyPatch, store: _Store, flags: dict[str, Any]
) -> None:
    """Fails when a flag is saved while a replica that cannot enforce it serves: that
    replica would refuse the bot, or, before the flag columns, serve it unflagged."""

    async def pending() -> str:
        return "pending"

    monkeypatch.setattr(bot_flags, "state", pending)
    with pytest.raises(ValueError, match=f"migration {bot_flags.BOT_FLAGS_MIGRATION} or later"):
        await account_admin.create_bot(_bot(**flags), by="ops", replace=False)
    assert store.saves == []
    assert await account_admin.create_bot(_bot(), by="ops", replace=False) is None


@pytest.mark.parametrize(
    ("flags", "refused"),
    [
        ({"read_only": True, "grants_only": True}, "read-only or grants-only, not both"),
        ({"grants_only_max_role": "writer"}, "a grants-only bot's"),
        ({"grants_only": True, "grants_only_max_role": "admin"}, "viewer or writer"),
        ({"acting_for": "always"}, "attribution or strict"),
    ],
)
def test_a_bot_is_narrowed_one_way(flags: dict[str, Any], refused: str) -> None:
    with pytest.raises(ValueError, match=refused):
        _bot(**flags)


@pytest.mark.parametrize(
    "flags", [{"read_only": True}, {"grants_only": True}, {"acting_for": "strict"}]
)
def test_a_platform_admin_bot_takes_no_narrowing_flag(flags: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="platform-admin bot takes no"):
        account_admin.bot_from(
            name="ops", org="acme", namespace_roles=[], platform_admin=True, **_TRUST, **flags
        )
