"""In another org, a check that names no namespace admits only the platform ops and the ops
in `gates.OTHER_ORG_OPS`, whose handlers ask the gate for every namespace they read or
write, so a platform grant decides each (docs/architecture/security.md, operators and tenant
content). An org-level op acts on the org itself, which no grant consents to.

The census covers every op whose gate target can name no namespace: the org-level ops
(`skip_namespace_authz` or `deployment_scoped`), the ops with no `namespace` field, and the
ops whose `namespace` is optional, called naming none. A wielded platform admin of another
org, holding a writer platform grant on a namespace of the org, is admitted to each listed
op at the org step alone and refused every other op below platform_admin with the org
refusal, so a new op is refused in another org until it is listed. Each listed op is
then run for the operator and for one of another org that holds no grant: its handler reads
only the namespaces a platform grant opens, at the role the grant gives. Pure unit: the
grant reads, the classification, the rows and SCIM are faked."""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Iterable, Iterator
from typing import Any

import pytest

from server.auth import aliases, authz, context, scim, service_accounts
from server.auth import directory as directory_module
from server.auth.fanout import resolve_fanout
from server.auth.jwt import AuthInfo
from server.core import grant_cache, pg
from server.core.grant_cache import GrantMap
from server.identity.api.models import NamespaceListAccessibleInput
from server.identity.app.namespace_membership import handle_namespace_list_accessible
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryGetByIdInput, MemoryUpdateByIdInput
from server.memory.app import update
from server.memory.app.handlers import handle_memory_get_by_id
from server.operations.base import Operation, Role, grant_rank
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.unit.principals import acting_as

ORG, NS = "acme", "shop"
# `notes` takes a viewer platform grant; `vault` a writer one, but it is restricted, which
# the org keeps from support whatever its grants say; `team` is the grant of a member of
# acme who shares the operator's handle.
NOTES, VAULT, TEAM = "notes", "vault", "team"
OPERATOR = AuthInfo(
    subject="sa:operator",
    org="ops",
    namespaces=("*",),
    roles=(Role.WRITER, Role.PLATFORM_ADMIN),
    is_service_account=True,
)
# An operator of another org whom acme's admins gave no grant.
STRANGER = dataclasses.replace(OPERATOR, subject="sa:stranger")
GRANTS = {
    "platform:sa:operator": {NS: "writer", NOTES: "viewer", VAULT: "writer"},
    "sa:operator": {TEAM: "admin"},
}


class _Directory:
    async def is_restricted(self, org: str, namespace: str) -> bool:
        return namespace == VAULT

    async def trunk_of(self, org: str, namespace: str) -> str:
        return ""

    def code_entry(self, org: str, namespace: str) -> None:
        return None

    def inheriting_branches(self, org: str, namespaces: Iterable[str]) -> dict[str, list[str]]:
        return {}

    async def fanout_namespaces(
        self, org: str, namespaces: Iterable[str], kinds: Any = None
    ) -> list[str]:
        return list(namespaces)


@pytest.fixture(autouse=True)
def held(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The operator holds platform grants in acme (`GRANTS`), and SCIM refuses no one."""

    async def grant_map(org: str, subject: str) -> GrantMap:
        ranks = GRANTS.get(subject, {}) if org == ORG else {}
        return GrantMap(ranks={ns: grant_rank(role) for ns, role in ranks.items()})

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
        assert gates._admits_other_org(op, OPERATOR, _target())
        return
    assert not gates._admits_other_org(op, OPERATOR, _target())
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
    assert not gates._admits_other_org(op, OPERATOR, named)
    own = gates.Target(
        org="ops", namespace=None, named_namespace=None, register_namespace=None, caller_only=False
    )
    assert not gates._admits_other_org(op, OPERATOR, own)


# -- each listed op, run for an operator of another org -------------------------------------

# Where each memory id lives: one per namespace.
IDS = {str(uuid.UUID(int=i)): ns for i, ns in enumerate((NS, NOTES, VAULT, TEAM), 1)}


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The (id, namespace) of each row a handler read: it reads a row only once the gate
    admitted the caller to its namespace."""
    read: list[tuple[str, str]] = []

    async def namespaces_of_id(org: str, memory_id: str, **_: Any) -> list[str]:
        return [IDS[memory_id]] if org == ORG else []

    async def get_by_id(memory_id: str, *, org: str, namespace: str, **_: Any) -> None:
        read.append((memory_id, namespace))

    monkeypatch.setattr(memory_repo, "namespaces_of_id", namespaces_of_id)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(update, "get_client", lambda: object())
    return read


@pytest.fixture(params=[False, True], ids=["clickhouse", "postgres"])
def listed(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The grant rows a namespace list reads, in either storage mode: ClickHouse-only
    reads them by spelling, the Postgres mode through the grant maps."""

    async def subject_aliases(org: str, subject: str) -> list[str]:
        return [subject]

    async def no_creator(org: str, subject: str, **_: Any) -> None:
        return None

    async def granted(org: str, spellings: list[str]) -> set[str]:
        return {ns for s in spellings for ns in GRANTS.get(s, {})} if org == ORG else set()

    monkeypatch.setattr(pg, "enabled", lambda: request.param)
    monkeypatch.setattr(aliases, "subject_aliases", subject_aliases)
    monkeypatch.setattr(service_accounts, "inheriting_creator", no_creator)
    monkeypatch.setattr(context, "_granted_namespaces", granted)


@pytest.mark.parametrize(
    ("caller", "reads", "writes"),
    [(OPERATOR, [NS, NOTES], [NS]), (STRANGER, [], [])],
    ids=["granted", "no grant"],
)
async def test_a_read_or_a_write_by_id_reaches_only_a_namespace_a_platform_grant_opens(
    rows: list[tuple[str, str]], caller: AuthInfo, reads: list[str], writes: list[str]
) -> None:
    """Fails when `memory.get_by_id` or `memory.update_by_id` reads a row the operator's
    grants do not open at its role: one with no grant, a restricted namespace, or the
    grant of a member who shares the operator's handle."""
    with acting_as(caller):
        for memory_id in IDS:
            out = await handle_memory_get_by_id(MemoryGetByIdInput(org=ORG, memory_id=memory_id))
            assert not out.found
        assert [ns for _, ns in rows] == reads
        rows.clear()
        for memory_id in IDS:
            out = await update.handle_memory_update_by_id(
                MemoryUpdateByIdInput(org=ORG, memory_id=memory_id, value="v")
            )
            assert not out.updated
        assert [ns for _, ns in rows] == writes


@pytest.mark.usefixtures("listed")
@pytest.mark.parametrize(
    ("caller", "roles"),
    [(OPERATOR, {NS: "writer", NOTES: "viewer"}), (STRANGER, {})],
    ids=["granted", "no grant"],
)
async def test_the_namespaces_listed_are_those_a_platform_grant_opens(
    caller: AuthInfo, roles: dict[str, str]
) -> None:
    """Fails when `namespace.list_accessible`, or the fan-out a `search.query` naming no
    namespace reads, names a namespace the operator's grants do not open there."""
    with acting_as(caller):
        out = await handle_namespace_list_accessible(NamespaceListAccessibleInput(org=ORG))
        assert {r.namespace: r.role for r in out.rows} == roles
        fanout = await resolve_fanout(ORG)
    assert sorted(fanout.namespaces) == sorted(roles)
