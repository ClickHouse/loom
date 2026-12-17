"""`outside_grant` over stand-ins for the grants and the directory: which grants the rule
reads as the registration's creator grant (`org_rule_readers._creator_grant`).

The creator is read from the registration (`grants.registered_creator`), never from the
grant: `grants.create` stamps `granted_by` with the caller, so an administrator can write
the shape `grant_self_admin` writes for themselves. The live-ClickHouse twin is
`tests/integration/test_code_store_outside_grant_directory_live_ch.py`.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.identity.app import org_rule_readers
from server.identity.store import grants as grants_repo

ORG, NS = "acme", "code-widgets"
BORN = datetime(2026, 12, 1, 12, 0, 0)
CREATOR = "maker@acme.example"
OUTSIDER = "bob@other.example"


def _person(
    subject: str,
    *,
    granted_at: datetime,
    role: str = "admin",
    also: tuple[str, ...] = (),
    granted_by: str | None = None,
) -> Any:
    return SimpleNamespace(
        subject=subject,
        also=also,
        role=role,
        status="active",
        granted_at=granted_at,
        granted_by=subject if granted_by is None else granted_by,
    )


def _world(
    monkeypatch: pytest.MonkeyPatch,
    people: list[Any],
    *,
    creator: tuple[str, datetime] | None = (CREATOR, BORN),
    ours: set[str] | None = None,
) -> None:
    monkeypatch.setattr(grants_repo, "people_page", AsyncMock(return_value=people))
    monkeypatch.setattr(grants_repo, "org_principals", AsyncMock(return_value=ours or set()))
    monkeypatch.setattr(grants_repo, "registered_creator", AsyncMock(return_value=creator))


async def test_the_registered_creators_admin_grant_dated_before_the_registration_is_not_outside(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, [_person(CREATOR, granted_at=BORN - timedelta(seconds=1))])
    assert await org_rule_readers.outside_grant(ORG, NS) is False


async def test_a_grant_dated_with_the_registration_second_is_the_creators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, [_person(CREATOR, granted_at=BORN)])
    assert await org_rule_readers.outside_grant(ORG, NS) is False


async def test_the_creator_is_known_under_any_spelling_and_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(
        monkeypatch,
        [_person("maker", also=("Maker@Acme.Example",), granted_at=BORN - timedelta(minutes=1))],
    )
    assert await org_rule_readers.outside_grant(ORG, NS) is False


async def test_an_outsider_granting_themselves_admin_is_outside_whatever_granted_by_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shape `grant_self_admin` writes (admin, `granted_by` the subject), written later
    by the subject who an insider made admin."""
    _world(monkeypatch, [_person(OUTSIDER, granted_at=BORN + timedelta(minutes=5))])
    assert await org_rule_readers.outside_grant(ORG, NS) is True


async def test_an_outsider_who_became_the_recorded_creator_is_outside_by_the_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row that records the outsider as its creator does not make a grant dated after the
    registration the creator's: the date decides."""
    _world(
        monkeypatch,
        [_person(OUTSIDER, granted_at=BORN + timedelta(days=1))],
        creator=(OUTSIDER, BORN),
    )
    assert await org_rule_readers.outside_grant(ORG, NS) is True


@pytest.mark.parametrize("role", ["viewer", "writer"])
async def test_only_an_admin_grant_is_the_creators(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    _world(monkeypatch, [_person(CREATOR, granted_at=BORN - timedelta(seconds=1), role=role)])
    assert await org_rule_readers.outside_grant(ORG, NS) is True


async def test_with_no_registration_no_grant_is_the_creators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, [_person(CREATOR, granted_at=BORN - timedelta(seconds=1))], creator=None)
    assert await org_rule_readers.outside_grant(ORG, NS) is True


async def test_the_creator_beside_an_outsider_does_not_hide_the_outsider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(
        monkeypatch,
        [
            _person(CREATOR, granted_at=BORN - timedelta(seconds=1)),
            _person(OUTSIDER, granted_at=BORN + timedelta(seconds=1), granted_by="ops@acme"),
        ],
    )
    assert await org_rule_readers.outside_grant(ORG, NS) is True


async def test_the_registration_is_read_only_when_a_grant_is_not_placed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(
        monkeypatch, [_person("alice@acme.example", granted_at=BORN)], ours={"alice@acme.example"}
    )
    assert await org_rule_readers.outside_grant(ORG, NS) is False
    grants_repo.registered_creator.assert_not_awaited()  # type: ignore[attr-defined]
