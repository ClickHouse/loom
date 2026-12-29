"""A presenter's own connected account, checked out for an observed source's listing
pass (server/knowledge/app/connected_accounts.py, `presenter_access`).

A defect these fail on: a listing sent through another person's account, through an
account of another kind or of a connection the person did not present through, through
one stopped since the pass opened it, for a source that is no longer observed or active,
or while mirrors do not serve; a request sent after the person stopped presenting, or
presented again through another connection, since the pass read their row.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.app import connected_accounts
from server.knowledge.domain import observed
from server.knowledge.domain import sources as domain
from server.knowledge.domain.connected_accounts import ConnectedAccount
from server.knowledge.store import connected_accounts as store
from server.knowledge.store import presenters as presenter_store
from server.settings import settings

ORG = "acme"
PERSON = "reader@example.com"
WIKI = domain.KnowledgeSource(
    org=ORG,
    namespace="support",
    name="team-wiki",
    kind="notion",
    source_id="5d1b7c1e-8f0a-4d63-9a51-0d1f2b3c4d5e",
    access=domain.OBSERVED_ACCESS,
)
ACCOUNT = ConnectedAccount(
    ORG,
    PERSON,
    "notion",
    "conn-1",
    credential_enc="sealed",
    active=True,
    connected_at=datetime(2026, 12, 1, tzinfo=UTC),
)


PRESENTING = presenter_store.presenter_row(
    ORG,
    "support",
    WIKI.source_id,
    PERSON,
    connection_id="conn-1",
    consented_at=datetime(2026, 12, 1, tzinfo=UTC),
    notice_version=observed.NOTICE_VERSION,
    version=5,
)
# The person's own presenter row on WIKI, as each check reads it; None for no row.
ROWS: dict[str, presenter_store.PresenterRow | None] = {}


@pytest.fixture
def standing(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """The person's own standing reads, each (person, connected since)."""
    reads: list[tuple[str, int]] = []
    ROWS["now"] = PRESENTING

    async def _own_rows(
        org: str, source_ids: Any, persons: Any, **_: Any
    ) -> dict[str, presenter_store.PresenterRow]:
        assert (org, list(source_ids), list(persons)) == (ORG, [WIKI.source_id], [PERSON])
        row = ROWS["now"]
        return {WIKI.source_id: row} if row is not None else {}

    async def _serving() -> bool:
        return True

    async def _fence(account: ConnectedAccount) -> None:
        return None

    async def _standing(org: str, person: str, since: int) -> None:
        reads.append((person, since))

    monkeypatch.setattr(connected_accounts.mirror_readiness, "serving", _serving)
    monkeypatch.setattr(connected_accounts, "_require_source_fence", _fence)
    monkeypatch.setattr(connected_accounts, "_standing", _standing)
    monkeypatch.setattr(presenter_store, "own_rows", _own_rows)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    return reads


def _check(account: ConnectedAccount, source: domain.KnowledgeSource = WIKI) -> None:
    asyncio.run(connected_accounts._presenter_standing(source, PERSON, "conn-1", account))


def _refused(call: Any, *, owner: bool = False) -> None:
    """`call` refuses: OwnerUnavailable for a confirmed loss of standing (`owner`), else
    the account is unavailable."""
    with pytest.raises(ValidationError) as e:
        call()
    assert isinstance(e.value, connected_accounts.OwnerUnavailable) == owner


def test_the_presenter_s_own_account_of_the_connection_they_presented_stands(
    standing: list[tuple[str, int]],
) -> None:
    _check(ACCOUNT)
    assert standing == [(PERSON, int(ACCOUNT.connected_at.timestamp()))]  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("account", "refusal"),
    [
        (dataclasses.replace(ACCOUNT, subject="other@example.com"), "unavailable"),
        (dataclasses.replace(ACCOUNT, kind="gdrive"), "unavailable"),
        (dataclasses.replace(ACCOUNT, org="other"), "unavailable"),
        (dataclasses.replace(ACCOUNT, connection_id="conn-2"), "owner"),
        (dataclasses.replace(ACCOUNT, active=False), "owner"),
    ],
)
def test_another_account_or_connection_is_refused(
    standing: list[tuple[str, int]], account: ConnectedAccount, refusal: str
) -> None:
    _refused(lambda: _check(account), owner=refusal == "owner")
    assert standing == []


@pytest.mark.parametrize(
    "source",
    [
        dataclasses.replace(WIKI, access=domain.MIRRORED_ACCESS),
        dataclasses.replace(WIKI, active=False),
    ],
)
def test_a_source_that_is_no_longer_observed_and_active_is_refused(
    standing: list[tuple[str, int]], source: domain.KnowledgeSource
) -> None:
    _refused(lambda: _check(ACCOUNT, source))
    assert standing == []


def test_mirrors_that_do_not_serve_refuse(
    standing: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _not_serving() -> bool:
        return False

    monkeypatch.setattr(connected_accounts.mirror_readiness, "serving", _not_serving)
    _refused(lambda: _check(ACCOUNT))


def test_each_request_checks_the_account_again(
    standing: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request is sent through an account the person stopped, or replaced
    with another connection, after the pass opened it."""
    held: dict[str, ConnectedAccount | None] = {"now": ACCOUNT}
    rotated: list[tuple[str, str, str]] = []

    async def _rotated(org: str, subject: str, kind: str, check: Any, **_: Any) -> Any:
        rotated.append((org, subject, kind))
        await check(ACCOUNT)
        return connected_accounts.Tokens("token-acme", "", (), None), ACCOUNT

    async def _get(org: str, subject: str, kind: str) -> ConnectedAccount | None:
        return held["now"]

    monkeypatch.setattr(connected_accounts, "_rotated", _rotated)
    monkeypatch.setattr(store, "get", _get)

    async def _scenario() -> None:
        access = await connected_accounts.presenter_access(
            WIKI, PERSON, "conn-1", deadline=time.monotonic() + 60
        )
        await access.check()
        held["now"] = dataclasses.replace(ACCOUNT, connection_id="conn-2")
        with pytest.raises(connected_accounts.OwnerUnavailable):
            await access.check()
        held["now"] = None
        with pytest.raises(ValidationError, match="unavailable"):
            await access.check()

    asyncio.run(_scenario())
    assert rotated == [(ORG, PERSON, "notion")]


@pytest.mark.parametrize(
    ("row", "stands"),
    [
        (dataclasses.replace(PRESENTING, state="waiting"), True),
        (dataclasses.replace(PRESENTING, state="stopped"), False),
        (dataclasses.replace(PRESENTING, connection_id="conn-2"), False),
        (None, False),
    ],
)
def test_each_check_reads_the_person_s_own_presenter_row_again(
    standing: list[tuple[str, int]],
    row: presenter_store.PresenterRow | None,
    stands: bool,
) -> None:
    """A person admitted from waiting reads waiting until the pass writes their row; one
    who stopped, or presented again through another connection, after the pass read the
    rows sends no further request."""
    ROWS["now"] = row
    if stands:
        _check(ACCOUNT)
        assert standing == [(PERSON, int(ACCOUNT.connected_at.timestamp()))]  # type: ignore[union-attr]
    else:
        _refused(lambda: _check(ACCOUNT), owner=True)
        assert standing == []
