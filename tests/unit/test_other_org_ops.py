"""In another org, a check that names no namespace admits only the platform ops and the ops
in `gates.OTHER_ORG_OPS`, whose handlers ask the gate for every namespace they read or
write, so a platform grant decides each (docs/architecture/security.md, operators and tenant
content). An org-level op acts on the org itself, which no grant consents to.

The census covers every op whose gate target can name no namespace: the org-level ops
(`skip_namespace_authz` or `deployment_scoped`), the ops with no `namespace` field, and the
ops whose `namespace` is optional, called naming none. A wielded platform admin of another
org, holding a writer platform grant on a namespace of the org, is admitted to each listed
op at the org step alone and refused every other op below platform_admin with the org
refusal, so a new op is refused in another org until it is listed. Pure unit: the grant
read, the classification and SCIM are faked."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.auth import authz, scim
from server.auth import directory as directory_module
from server.auth.jwt import AuthInfo
from server.core import grant_cache
from server.core.grant_cache import GrantMap
from server.operations.base import Operation, Role, grant_rank
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates

ORG, NS = "acme", "shop"
OPERATOR = AuthInfo(
    subject="sa:operator",
    org="ops",
    namespaces=("*",),
    roles=(Role.WRITER, Role.PLATFORM_ADMIN),
    is_service_account=True,
)


class _Directory:
    async def is_restricted(self, org: str, namespace: str) -> bool:
        return False


@pytest.fixture(autouse=True)
def held(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The operator holds a writer platform grant on `shop` in acme, and SCIM refuses no
    one."""

    async def grant_map(org: str, subject: str) -> GrantMap:
        if (org, subject) == (ORG, "platform:sa:operator"):
            return GrantMap(ranks={NS: grant_rank("writer")})
        return GrantMap(ranks={})

    async def refuses_auth(auth: AuthInfo, *, org: str) -> bool:
        return False

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(directory_module, "_directory", _Directory())
    monkeypatch.setattr(scim, "refuses_auth", refuses_auth)
    yield


def _names_none(op: Operation) -> bool:
    """Whether the op's gate target can name no namespace."""
    fields = op.input_model.model_fields
    if op.skip_namespace_authz or op.deployment_scoped or "namespace" not in fields:
        return True
    return not fields["namespace"].is_required()


# A listed op is in it too: the gate sees a request before its model is validated, so a
# `search.query` naming no namespace reaches the org step.
CENSUS = sorted(
    {name for name, op in OPERATIONS_BY_NAME.items() if _names_none(op)} | set(gates.OTHER_ORG_OPS)
)


def _target() -> gates.Target:
    return gates.Target(
        org=ORG, namespace=None, named_namespace=None, register_namespace=None, caller_only=False
    )


def test_each_listed_op_names_its_per_namespace_gate_call() -> None:
    """Fails when a listed op is gone, or has no entry naming the gate call its handler
    makes for each namespace."""
    for name, call in gates.OTHER_ORG_OPS.items():
        assert name in OPERATIONS_BY_NAME, name
        assert "authz." in call, name


@pytest.mark.parametrize("name", CENSUS)
async def test_an_op_naming_no_namespace_in_another_org(name: str) -> None:
    op = OPERATIONS_BY_NAME[name]
    if op.required_role is Role.PLATFORM_ADMIN:
        await authz.check_authorized(OPERATOR, op.required_role, ORG, None, **authz.gate_flags(op))
        return
    if name in gates.OTHER_ORG_OPS:
        assert await gates._admits_other_org(op, OPERATOR, _target())
        return
    assert not await gates._admits_other_org(op, OPERATOR, _target())
    with pytest.raises(PermissionError, match="token is for another org"):
        await authz.check_authorized(OPERATOR, op.required_role, ORG, None, **authz.gate_flags(op))


@pytest.mark.parametrize(
    "name",
    [
        "namespace.register",
        "namespace.join",
        "collection.create",
        "delegation.grant",
        "tracker.source.add",
        "code.repo.add",
    ],
)
async def test_the_ops_that_would_give_the_operator_access_are_refused(name: str) -> None:
    """Each writes a grant or a row naming its caller: through them a platform admin would
    give itself access in an org whose admins gave it none."""
    assert name in CENSUS and name not in gates.OTHER_ORG_OPS
    op = OPERATIONS_BY_NAME[name]
    with pytest.raises(PermissionError, match="token is for another org"):
        await authz.check_authorized(OPERATOR, op.required_role, ORG, None, **authz.gate_flags(op))


async def test_a_handlers_own_check_with_no_namespace_needs_platform_admin() -> None:
    for role in (Role.VIEWER, Role.WRITER, Role.ADMIN, Role.ORG_ADMIN):
        with pytest.raises(PermissionError, match="token is for another org"):
            await authz.check_authorized(OPERATOR, role, ORG, None)
    await authz.check_authorized(OPERATOR, Role.PLATFORM_ADMIN, ORG, None)


async def test_a_listed_op_naming_a_namespace_goes_to_the_gate() -> None:
    """The org step alone admits only a call that names no namespace; one that names a
    namespace is the grant's to decide."""
    op = OPERATIONS_BY_NAME["memory.get_by_id"]
    named = gates.Target(
        org=ORG, namespace=NS, named_namespace=NS, register_namespace=NS, caller_only=False
    )
    assert not await gates._admits_other_org(op, OPERATOR, named)
    own = gates.Target(
        org="ops", namespace=None, named_namespace=None, register_namespace=None, caller_only=False
    )
    assert not await gates._admits_other_org(op, OPERATOR, own)
