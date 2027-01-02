"""The `grants` operations the registry serves; wire models are in models_grants.py."""

from __future__ import annotations

from server.core.principals import is_public
from server.identity.api.models_grants import (
    GrantsAcceptInviteInput,
    GrantsAcceptInviteOutput,
    GrantsApproveInput,
    GrantsApproveOutput,
    GrantsCancelInviteInput,
    GrantsCancelInviteOutput,
    GrantsCreateInput,
    GrantsCreateOutput,
    GrantsInviteInput,
    GrantsInviteOutput,
    GrantsListInput,
    GrantsListInvitesInput,
    GrantsListInvitesOutput,
    GrantsListOutput,
    GrantsPendingForMeInput,
    GrantsPendingForMeOutput,
    GrantsResolveInput,
    GrantsResolveOutput,
    GrantsRevokeInput,
    GrantsRevokeOutput,
    GrantsShareAgentInput,
    GrantsShareAgentOutput,
    GrantsUnshareAgentInput,
    GrantsUnshareAgentOutput,
)
from server.identity.app.agent_shares import (
    handle_grants_share_agent,
    handle_grants_unshare_agent,
)
from server.identity.app.grants import (
    grants_create_audit_subject,
    handle_grants_approve,
    handle_grants_create,
    handle_grants_list,
    handle_grants_pending_for_me,
    handle_grants_resolve,
    handle_grants_revoke,
    resolve_audit_subject,
)
from server.identity.app.invites import (
    accept_audit_subject,
    handle_grants_accept_invite,
    handle_grants_cancel_invite,
    handle_grants_invite,
    handle_grants_list_invites,
    invite_audit_subject,
)
from server.operations.base import Operation, Role, no_dry_run


def _public_person_fields(input: GrantsCreateInput) -> tuple[str, ...]:
    """A grant to `public` opens a collection outside the org: only a person decides it,
    on any transport but MCP."""
    return ("subject",) if is_public(input.subject) else ()


def _keeps_grants_create_answer(input: GrantsCreateInput) -> bool:
    """A dry run, or a grant to `public` without its confirmation hash, previews what the
    caller reads now without writing a grant: a resend under its key runs again."""
    if input.dry_run:
        return False
    return not (is_public(input.subject) and not input.preview_sha256)


grants_create = Operation(
    name="grants.create",
    input_model=GrantsCreateInput,
    output_model=GrantsCreateOutput,
    handler=handle_grants_create,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=grants_create_audit_subject,
    person_fields=_public_person_fields,
    administers_access=True,
    keeps_answer=_keeps_grants_create_answer,
)

grants_list = Operation(
    name="grants.list",
    input_model=GrantsListInput,
    output_model=GrantsListOutput,
    handler=handle_grants_list,
    idempotent=True,
    # Any member of the namespace can see who else is in. Owners can
    # still revoke; knowing the member list doesn't leak content.
    # Non-members fall through check_authorized's grants-table lookup
    # and get 403.
    required_role=Role.VIEWER,
    audit=False,
    administers_access=True,
)

# A reconciler's question, an admin's as the grants it then writes are: which people a live
# grant on the namespace already covers. It writes nothing, but it tells an admin which
# member each of up to 500 addresses is the verified email or alias of, so each answer is
# audited, with the count of the spellings and their keyed hashes and nothing of the
# answer. No replay, since a stored answer would outlive the grants it describes.
grants_resolve = Operation(
    name="grants.resolve",
    maturity="experimental",
    input_model=GrantsResolveInput,
    output_model=GrantsResolveOutput,
    handler=handle_grants_resolve,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=resolve_audit_subject,
    replays=False,
    administers_access=True,
)

grants_pending_for_me = Operation(
    name="grants.pending_for_me",
    maturity="experimental",
    input_model=GrantsPendingForMeInput,
    output_model=GrantsPendingForMeOutput,
    handler=handle_grants_pending_for_me,
    idempotent=True,
    # Org-level: the subject's admin grants decide which namespaces' queues
    # are read, a flat token holding admin or above also reads the namespaces
    # with no admin, and the per-namespace gate grants.approve checks keeps
    # each row; the transport's role gate is the floor, the query and that
    # gate are the scope.
    required_role=Role.VIEWER,
    audit=False,
    deployment_scoped=True,
)

grants_revoke = Operation(
    name="grants.revoke",
    maturity="experimental",
    input_model=GrantsRevokeInput,
    output_model=GrantsRevokeOutput,
    handler=handle_grants_revoke,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    administers_access=True,
    # A dry run previews the places a revoke of `everyone` or `public` would withhold under
    # what the caller reads now and writes nothing: a retry sent with its key runs again.
    keeps_answer=no_dry_run,
)

grants_approve = Operation(
    name="grants.approve",
    maturity="experimental",
    input_model=GrantsApproveInput,
    output_model=GrantsApproveOutput,
    handler=handle_grants_approve,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    administers_access=True,
)

# The calling agent's own namespace only, where its token is writer; the
# handler refuses any caller that is not that namespace's agent.
grants_share_agent = Operation(
    name="grants.share_agent",
    maturity="experimental",
    input_model=GrantsShareAgentInput,
    output_model=GrantsShareAgentOutput,
    handler=handle_grants_share_agent,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)

grants_unshare_agent = Operation(
    name="grants.unshare_agent",
    maturity="experimental",
    input_model=GrantsUnshareAgentInput,
    output_model=GrantsUnshareAgentOutput,
    handler=handle_grants_unshare_agent,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)

grants_invite = Operation(
    name="grants.invite",
    maturity="experimental",
    input_model=GrantsInviteInput,
    output_model=GrantsInviteOutput,
    handler=handle_grants_invite,
    # A retry after a lost reply makes a second link; the first stays listed to cancel.
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=invite_audit_subject,
    # The answer carries the invite link: the idempotency cache never keeps it.
    replays=False,
    administers_access=True,
)

grants_list_invites = Operation(
    name="grants.list_invites",
    maturity="experimental",
    input_model=GrantsListInvitesInput,
    output_model=GrantsListInvitesOutput,
    handler=handle_grants_list_invites,
    idempotent=True,
    # The addresses invited are the admins' to see, as the people to approve are.
    required_role=Role.ADMIN,
    audit=False,
    administers_access=True,
)

grants_cancel_invite = Operation(
    name="grants.cancel_invite",
    maturity="experimental",
    input_model=GrantsCancelInviteInput,
    output_model=GrantsCancelInviteOutput,
    handler=handle_grants_cancel_invite,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    administers_access=True,
)

# The person accepting holds no grant on the namespace yet: the link's secret is what
# admits them, and the handler checks it, the person and the org.
grants_accept_invite = Operation(
    name="grants.accept_invite",
    maturity="experimental",
    input_model=GrantsAcceptInviteInput,
    output_model=GrantsAcceptInviteOutput,
    handler=handle_grants_accept_invite,
    # A second call by its accepter is answered the role they hold, writing no grant,
    # while it is at least the link's, else 404; anyone else's finds the link used and
    # answers 404.
    idempotent=False,
    required_role=Role.VIEWER,
    audit=True,
    audit_subject=accept_audit_subject,
    skip_namespace_authz=True,
    # The answer is the role the caller holds now, and what admitted the call (the link's
    # secret and its maker's standing) is no check a stored answer records: the
    # idempotency cache keeps none, so a repeat is answered by the handler.
    replays=False,
)


OPERATIONS: list[Operation] = [
    grants_create,
    grants_list,
    grants_resolve,
    grants_pending_for_me,
    grants_revoke,
    grants_approve,
    grants_share_agent,
    grants_unshare_agent,
    grants_invite,
    grants_list_invites,
    grants_cancel_invite,
    grants_accept_invite,
]
