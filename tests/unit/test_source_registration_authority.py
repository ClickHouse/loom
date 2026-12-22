"""A source's registration is the registrant's authority, which Loom keeps and decides
again by the registrant's own reach: the audience of the request that reads the source
never cuts it, or a read for an audience would stop the source it reads from."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, reach, source_registration
from server.auth.source_registration import Approval, Scope
from server.operations.base import Role
from server.settings import settings
from tests.unit.principals import principal

ORG, NS = "acme", "col-wiki"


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
