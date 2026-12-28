"""A source's registration is the registrant's authority, which Loom keeps and decides
again by the registrant's own reach: the audience of the request that reads the source
never cuts it, or a read for an audience would stop the source it reads from. A cell that
cannot read the org's tenancy row cannot tell, and raises its 503 rather than refusing."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, reach, source_registration, tenancy
from server.auth.source_registration import Approval, Scope
from server.core import pg
from server.core.errors import BackendUnavailableError
from server.operations.base import Role
from server.settings import settings
from tests.unit.principals import principal

ORG, NS = "acme", "col-wiki"
_IS_HELD = tenancy.is_held  # the fixture stands it in


@pytest.fixture
def registrant(monkeypatch: pytest.MonkeyPatch) -> Approval:
    """An approval whose every check before the role law passes; the role law admits."""

    async def _yes(*_: Any, **__: Any) -> bool:
        return True

    async def _none(*_: Any, **__: Any) -> None:
        return None

    async def _no(*_: Any, **__: Any) -> bool:
        return False

    async def _reader(org: str, subject: str) -> Any:
        return SimpleNamespace(subject="alice", emails=())

    async def _reads_nothing(org: str, audience: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(source_registration.cell, "gate_reason", lambda: None)
    monkeypatch.setattr(authz, "org_admin_of", lambda claims, org: True)
    monkeypatch.setattr(source_registration.tenancy, "is_held", _yes)
    monkeypatch.setattr(source_registration.tenancy, "check_registry", _none)
    monkeypatch.setattr(Approval, "_revocations", _none)
    monkeypatch.setattr(source_registration, "resolve_reader", _reader)
    monkeypatch.setattr(source_registration.scim, "any_deactivated", _no)
    monkeypatch.setattr(authz, "check_acted_for", _none)
    monkeypatch.setattr(authz, "_check_caller", _none)
    monkeypatch.setattr(reach, "_namespaces", _reads_nothing)
    claims = dataclasses.replace(
        principal("admin", "org_admin", subject="alice", service_account=False, org=ORG),
        issued_at=int(source_registration._now()) - 10,
        signing_authority=SimpleNamespace(current=lambda: True),
    )
    scope = Scope(ORG, NS, "src-1", "g-1", "a" * 64)
    return Approval(scope=scope, registrant="alice", claims=claims)


async def test_a_read_for_an_audience_keeps_the_registrant_s_authority(
    registrant: Approval,
) -> None:
    group = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))
    with reach.bound(group):
        await registrant.validate(fresh=False)
        assert not reach.audience_cut()


async def test_the_same_check_through_the_request_gate_is_cut(registrant: Approval) -> None:
    """The control: the request gate's audience step refuses what the registrant's kept
    authority admits, so the test above would fail if registration took that gate."""
    group = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))
    with reach.bound(group), pytest.raises(reach.AudienceWithheld):
        await authz._check_authorized_claims(registrant.claims, Role.ADMIN, ORG, NS)


async def test_an_unread_tenancy_row_raises_the_cell_checks_503_and_refuses_nothing(
    registrant: Approval, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a cell whose read of the org's tenancy row failed refuses the approval
    (`Refused`), which a crawl op answers as a refused credential: the row is unread, not
    absent, so the check raises the cell check's 503 (`tenancy.is_held` with
    `unread_raises`) and admits nothing."""

    async def _unread(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("the tenancy store did not answer")

    monkeypatch.setattr(settings, "cell", "cell-a")
    monkeypatch.setattr(tenancy, "is_held", _IS_HELD)
    monkeypatch.setattr(tenancy, "_held", set())
    monkeypatch.setattr(tenancy, "_elsewhere", set())
    monkeypatch.setattr(tenancy, "_read_lately", lambda _reads, _org: False)
    monkeypatch.setattr(pg, "fetchval", _unread)
    with pytest.raises(BackendUnavailableError) as raised:
        await registrant.validate(fresh=False)
    assert raised.value.extra["operation"] == "tenancy"
