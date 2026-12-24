"""platform_admin is the deployment's operations role: it counts at a check that asks for
platform_admin itself and at no tenant check, where a token counts as it would without it
(docs/architecture/security.md, operators and tenant content). A platform admin's sign-in
carries the person's own role beside it, a bare platform-admin token reaches no namespace,
and the org-wide authorities admit no platform admin in a tenant org."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import authz, context, login
from server.auth.jwt import AuthInfo
from server.core import grant_cache
from server.core.errors import AuthInsufficientError
from server.core.grant_cache import GrantMap
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import handlers as erasure
from server.operations.base import Role
from server.settings import settings
from tests.unit.principals import acting_as

ORG = "acme"


def _token(*roles: Role, org: str = ORG, **fields: Any) -> AuthInfo:
    return AuthInfo(
        subject=fields.pop("subject", "op@example.com"),
        org=org,
        namespaces=fields.pop("namespaces", ("*",)),
        roles=roles,
        is_service_account=fields.pop("is_service_account", False),
        **fields,
    )


@pytest.fixture
def no_grants(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def grant_map(org: str, subject: str) -> GrantMap:
        return GrantMap(ranks={})

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    yield


def test_has_role_counts_platform_admin_only_for_itself() -> None:
    """Fails when platform_admin outranks a tenant role again: every op declaring ADMIN or
    ORG_ADMIN would pass for it."""
    bare = _token(Role.PLATFORM_ADMIN, is_service_account=True, subject="sa:ops")
    assert bare.has_role(Role.PLATFORM_ADMIN)
    assert not any(bare.has_role(r) for r in (Role.VIEWER, Role.WRITER, Role.ADMIN, Role.ORG_ADMIN))
    assert bare.tenant_roles == ()
    signed_in = _token(Role.WRITER, Role.PLATFORM_ADMIN)
    assert signed_in.has_role(Role.WRITER) and signed_in.has_role(Role.PLATFORM_ADMIN)
    assert not signed_in.has_role(Role.ADMIN) and not signed_in.has_role(Role.ORG_ADMIN)
    assert signed_in.tenant_roles == (Role.WRITER,)


def test_an_unwielded_platform_admin_counts_as_its_member_role_alone() -> None:
    """A third-party client's session never wields the role: it counts as nothing, not as
    writer or org_admin, and the member role beside it still counts."""
    session = _token(Role.ORG_ADMIN, Role.PLATFORM_ADMIN, session_id="family-1")
    assert Role.PLATFORM_ADMIN not in session.wielded_roles
    assert not session.has_role(Role.PLATFORM_ADMIN)
    assert session.has_role(Role.ORG_ADMIN)
    bare = _token(Role.PLATFORM_ADMIN, session_id="family-1")
    assert bare.wielded_roles == () and not bare.has_role(Role.VIEWER)


def test_a_platform_admins_sign_in_carries_the_member_role_beside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "platform_admins", "op")
    assert login.platform_roles("op") == ["writer", "platform_admin"]
    assert login.platform_roles("ann") == ["writer"]
    assert login._with_member_role(["writer", "platform_admin"], "org_admin") == [
        "org_admin",
        "platform_admin",
    ]
    assert login.with_platform_admin(["org_admin"]) == ["org_admin", "platform_admin"]
    assert login.with_platform_admin(["writer", "platform_admin"]) == ["writer", "platform_admin"]


async def test_a_bare_platform_admin_token_reaches_no_namespace_of_its_own_org(
    no_grants: None,
) -> None:
    bot = _token(Role.PLATFORM_ADMIN, is_service_account=True, subject="sa:ops")
    for role in (Role.VIEWER, Role.WRITER):
        with pytest.raises(PermissionError):
            await authz.check_authorized(bot, role, ORG, "shop")


def test_the_org_wide_authorities_admit_no_platform_admin() -> None:
    """Fails when a platform admin of the org, or of another org, gains an org admin's
    authority or its reach by the role alone."""
    for token in (
        _token(Role.WRITER, Role.PLATFORM_ADMIN),
        _token(Role.WRITER, Role.PLATFORM_ADMIN, org="ops"),
        _token(Role.PLATFORM_ADMIN, is_service_account=True, subject="sa:ops"),
    ):
        assert not authz.org_admin_of(token, ORG)
        assert not authz.org_reach(token, ORG)
        assert not authz.holds_org_admin(token, ORG)
        assert not context.reads_every_namespace(token, ORG)
    installer = _token(Role.ORG_ADMIN, Role.PLATFORM_ADMIN)
    assert authz.org_admin_of(installer, ORG) and authz.org_reach(installer, ORG)
    assert not authz.org_reach(installer, "other")


@pytest.mark.parametrize("name", ["shop~derived", "acl-" + "a" * 24])
async def test_erasure_request_refuses_a_reserved_name_to_a_platform_admin_too(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A mirror, a code store or a derived shadow goes with what it derives from, by the
    org's own act: no caller erases one by its reserved name."""
    from server.core.naming import is_reserved_name

    assert is_reserved_name(name)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    operator = _token(Role.ORG_ADMIN, Role.PLATFORM_ADMIN)
    with acting_as(operator), pytest.raises(AuthInsufficientError):
        await erasure.handle_erasure_request(
            ErasureRequestInput(
                org=ORG, scope_type="namespace", scope_value=name, requester="op@example.com"
            )
        )
