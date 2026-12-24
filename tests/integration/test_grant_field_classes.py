"""The field classes of a namespace grant against the grant store, through the grant,
membership and snapshot calls in this process: a grant written with classes lists them
in `grants.list` and in the gate's grant map; a role change by `grants.create` that names
none, a member's `namespace.join` asking for more and the admin's approval keep them;
`[]` clears them; a revocation clears them, so a new grant starts with none; and a
snapshot carries them to the namespace it is restored into.

A defect these fail on: a grant row written without the classes of the live row it
replaces, a list or grant map that reads another row's, a revocation whose classes come
back with the next grant, and a snapshot or restore that drops them. The store is the
suite's authority, ClickHouse or Postgres; the wire and refusal cases are the unit
tests' (`test_field_access.py`, `test_ch_decision_settings.py`). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from server.auth import field_access
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import grant_cache
from server.identity.api.models import (
    NamespaceJoinInput,
    NamespaceRegisterInput,
    NamespaceRestoreInput,
    NamespaceSnapshotInput,
)
from server.identity.api.models_grants import (
    GrantsApproveInput,
    GrantsCreateInput,
    GrantsListInput,
    GrantsRevokeInput,
)
from server.identity.app import grants
from server.identity.app.namespace import handle_namespace_register
from server.identity.app.namespace_membership import handle_namespace_join
from server.identity.app.namespace_snapshot import (
    handle_namespace_restore,
    handle_namespace_snapshot,
)
from server.operations.base import GrantRoleStr, Role
from tests.integration._in_process import stores
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "support"
COPY = "support-copy"
OWNER = "owner@example.com"
JANE = "jane@example.com"


@pytest.fixture(autouse=True)
def rolled_out(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the migration that adds the grant column."""

    async def ready() -> None:
        return None

    monkeypatch.setattr(field_access, "require_rollout", ready)
    yield


async def _as[T](org: str, subject: str, role: Role, call: Callable[[], Awaitable[T]]) -> T:
    """`call()` awaited as `subject` of `org` with `role` in both namespaces."""
    caller = AuthInfo(
        subject=subject, org=org, namespaces=(NS, COPY), roles=(role,), is_service_account=False
    )
    token = current_auth_var.set(caller)
    try:
        return await call()
    finally:
        current_auth_var.reset(token)


async def _grant(org: str, role: GrantRoleStr, **kw: Any) -> list[str]:
    out = await _as(
        org,
        OWNER,
        Role.ADMIN,
        lambda: grants.handle_grants_create(
            GrantsCreateInput(org=org, namespace=NS, subject=JANE, role=role, **kw)
        ),
    )
    return out.field_classes


async def _listed(org: str, namespace: str = NS) -> dict[str, Any]:
    """Jane's row of `namespace`'s grant list, and the classes the deployment defines."""
    out = await _as(
        org,
        OWNER,
        Role.ADMIN,
        lambda: grants.handle_grants_list(GrantsListInput(org=org, namespace=namespace)),
    )
    (row,) = (r for r in out.rows if r.subject == JANE)
    return {
        "role": row.role,
        "pending_role": row.pending_role,
        "field_classes": row.field_classes,
        "defined": out.defined_field_classes,
    }


async def _gate(org: str, namespace: str = NS) -> frozenset[str]:
    """The classes the namespace gate reads for Jane there, from the store."""
    grant_cache.clear()
    return (await grant_cache.grant_map(org, JANE)).classes_on(namespace)


async def _register(org: str) -> None:
    await _as(
        org,
        OWNER,
        Role.ADMIN,
        lambda: handle_namespace_register(
            NamespaceRegisterInput(org=org, namespace=NS, owner_email=OWNER)
        ),
    )


async def test_a_role_change_keeps_the_classes_and_an_empty_list_clears_them() -> None:
    org = unique_org("grant-classes")
    async with stores():
        assert await _grant(org, "viewer", field_classes=["contact"]) == ["contact"]
        created = await _listed(org)
        created_gate = await _gate(org)
        assert await _grant(org, "writer") == ["contact"]
        changed = await _listed(org)
        changed_gate = await _gate(org)
        assert await _grant(org, "writer", field_classes=[]) == []
        cleared = await _listed(org)
        cleared_gate = await _gate(org)
    assert created["field_classes"] == ["contact"] and created_gate == {"contact"}
    assert {"contact", "customer_id", "security_posture"} <= set(created["defined"])
    assert (changed["role"], changed["field_classes"]) == ("writer", ["contact"])
    assert changed_gate == {"contact"}
    assert cleared["field_classes"] == [] and cleared_gate == frozenset()


async def test_a_members_join_and_its_approval_keep_the_classes() -> None:
    org = unique_org("grant-classes-join")
    async with stores():
        await _register(org)
        await _grant(org, "viewer", field_classes=["contact"])
        joined = await _as(
            org,
            JANE,
            Role.VIEWER,
            lambda: handle_namespace_join(NamespaceJoinInput(org=org, namespace=NS, role="writer")),
        )
        asked = await _listed(org)
        await _as(
            org,
            OWNER,
            Role.ADMIN,
            lambda: grants.handle_grants_approve(
                GrantsApproveInput(org=org, namespace=NS, subject=JANE)
            ),
        )
        approved = await _listed(org)
        approved_gate = await _gate(org)
    assert (joined.status, joined.requested_role) == ("pending", "writer")
    assert (asked["role"], asked["pending_role"], asked["field_classes"]) == (
        "viewer",
        "writer",
        ["contact"],
    )
    assert (approved["role"], approved["pending_role"], approved["field_classes"]) == (
        "writer",
        None,
        ["contact"],
    )
    assert approved_gate == {"contact"}


async def test_a_revocation_clears_the_classes_for_the_next_grant() -> None:
    org = unique_org("grant-classes-revoke")
    async with stores():
        await _grant(org, "viewer", field_classes=["contact", "customer_id"])
        revoked = await _as(
            org,
            OWNER,
            Role.ADMIN,
            lambda: grants.handle_grants_revoke(
                GrantsRevokeInput(org=org, namespace=NS, subject=JANE)
            ),
        )
        assert revoked.revoked
        gone_gate = await _gate(org)
        again = await _grant(org, "viewer")
        again_gate = await _gate(org)
    assert gone_gate == frozenset()
    assert again == [] and again_gate == frozenset()


async def test_a_snapshot_carries_the_classes_to_its_restore() -> None:
    org = unique_org("grant-classes-restore")
    async with stores():
        await _register(org)
        await _grant(org, "viewer", field_classes=["customer_id"])
        snap = await _as(
            org,
            OWNER,
            Role.ADMIN,
            lambda: handle_namespace_snapshot(NamespaceSnapshotInput(org=org, namespace=NS)),
        )
        restored = await _as(
            org,
            OWNER,
            Role.ADMIN,
            lambda: handle_namespace_restore(
                NamespaceRestoreInput(org=org, target_namespace=COPY, payload=snap)
            ),
        )
        copied = await _listed(org, COPY)
        copied_gate = await _gate(org, COPY)
    (jane,) = (g for g in snap.grants if g.subject == JANE)
    assert jane.field_classes == ["customer_id"]
    assert restored.restored
    assert (copied["role"], copied["field_classes"]) == ("viewer", ["customer_id"])
    assert copied_gate == {"customer_id"}
