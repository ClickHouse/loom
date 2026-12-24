"""The `delegation.*` operations: a bot asks for a person's consent link, and the person
approves it; the person lists and revokes their consents, and an org admin every person's.
An org admin sets, revokes and lists the group consents that let a bot read as a group's
members. Wire models are in models_delegation.py."""

from __future__ import annotations

from typing import Any

from server.identity.api.models_delegation import (
    AdminConsentListInput,
    AdminConsentListOutput,
    AdminConsentRevokeInput,
    AdminConsentRevokeOutput,
    AdminConsentSetInput,
    AdminConsentSetOutput,
    DelegationConsentLinkInput,
    DelegationConsentLinkOutput,
    DelegationGrantInput,
    DelegationGrantOutput,
    DelegationListInput,
    DelegationListOutput,
    DelegationRevokeInput,
    DelegationRevokeOutput,
)
from server.identity.app import delegation as h
from server.operations.base import Operation, Role


def _admin_op(name: str, inp: Any, out: Any, handler: Any, **kw: Any) -> Operation:
    # The admin of the org the input names, never a namespace's admin. The store writes
    # each change's own audit row, with ids only.
    return Operation(
        name=name,
        input_model=inp,
        output_model=out,
        handler=handler,
        required_role=Role.ORG_ADMIN,
        skip_namespace_authz=True,
        maturity="experimental",
        idempotent=True,
        audit=False,
        **kw,
    )


OPERATIONS: list[Operation] = [
    # Any member of the org reaches the handler, which answers only a bot's own token. That
    # token carries namespace roles and no org role, and the op names no namespace, so the
    # gate admits it on its best namespace role in its own org (`deployment_scoped`). The
    # link is signed and single-use, so no replay keeps it.
    Operation(
        name="delegation.consent_link",
        input_model=DelegationConsentLinkInput,
        output_model=DelegationConsentLinkOutput,
        handler=h.handle_consent_link,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        deployment_scoped=True,
        maturity="experimental",
        idempotent=True,
        audit=True,
        audit_subject=h.consent_link_audit_subject,
        replays=False,
    ),
    # Any member of the org reaches the handler, which answers only the person's own
    # sign-in session: the person approves, never a client on their behalf. A bot's
    # namespace-scoped token reaches it too, as for the link, and is refused there.
    Operation(
        name="delegation.grant",
        input_model=DelegationGrantInput,
        output_model=DelegationGrantOutput,
        handler=h.handle_grant,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        deployment_scoped=True,
        maturity="experimental",
        idempotent=False,
        audit=True,
        audit_subject=h.grant_audit_subject,
        replays=False,
    ),
    # The listing names no namespace, as audit.list does: the handler scopes the statement
    # to the caller (the person, or an org admin's org) and cuts every row to the caller's
    # view. A token scoped to namespaces passes the gate on its best role in the org.
    Operation(
        name="delegation.list",
        input_model=DelegationListInput,
        output_model=DelegationListOutput,
        handler=h.handle_delegation_list,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        row_scoped=True,
        maturity="experimental",
        idempotent=True,
    ),
    # The handler decides who may revoke: the consent's person, an org admin whose view
    # reaches it, or an admin of a namespace it names; anyone else is told it is missing.
    # No stored answer: the answer is a read under the caller's access now, and the
    # handler notes no single namespace a repeat could be checked on. A repeat runs and is
    # decided again; a consent already revoked answers `revoked: false`.
    Operation(
        name="delegation.revoke",
        input_model=DelegationRevokeInput,
        output_model=DelegationRevokeOutput,
        handler=h.handle_delegation_revoke,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        row_scoped=True,
        maturity="experimental",
        idempotent=True,
        audit=True,
        destructive=True,
        audit_subject=h.revoke_audit_subject,
        replays=False,
    ),
    _admin_op(
        "delegation.admin_consent.set",
        AdminConsentSetInput,
        AdminConsentSetOutput,
        h.handle_admin_consent_set,
    ),
    _admin_op(
        "delegation.admin_consent.revoke",
        AdminConsentRevokeInput,
        AdminConsentRevokeOutput,
        h.handle_admin_consent_revoke,
        destructive=True,
    ),
    _admin_op(
        "delegation.admin_consent.list",
        AdminConsentListInput,
        AdminConsentListOutput,
        h.handle_admin_consent_list,
    ),
]
