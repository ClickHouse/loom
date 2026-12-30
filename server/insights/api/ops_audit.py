"""The `audit` operations the registry serves; wire models are in models_audit.py."""

from __future__ import annotations

from server.insights.api.models_audit import (
    AuditListInput,
    AuditListOutput,
    AuditMirrorPurgesInput,
)
from server.insights.api.models_reads import AuditReadsInput, AuditReadsOutput
from server.insights.app.audit import handle_audit_list, handle_audit_mirror_purges
from server.insights.app.reads import handle_audit_reads
from server.operations.base import Operation, Role
from server.operations.reply_shape import DEFAULT_SHAPE, ReplyShape

audit_list = Operation(
    name="audit.list",
    maturity="experimental",
    input_model=AuditListInput,
    output_model=AuditListOutput,
    handler=handle_audit_list,
    idempotent=True,
    # VIEWER (not ADMIN) because the handler self-scopes: org admins see org-wide, everyone
    # else only their accessible namespaces.
    required_role=Role.VIEWER,
    # The op lists rows of every namespace the caller reads, so the transport has no one
    # namespace to check: the handler authorizes a named namespace and scopes the read
    # that names none. A token scoped to namespaces passes the gate on its best role in
    # the org.
    skip_namespace_authz=True,
    row_scoped=True,
    audit=False,  # querying audit shouldn't itself flood the audit log
)


audit_reads = Operation(
    name="audit.reads",
    maturity="experimental",
    input_model=AuditReadsInput,
    output_model=AuditReadsOutput,
    handler=handle_audit_reads,
    idempotent=True,
    # As audit.list: the handler admits the caller by its admin reach on each namespace,
    # so a collection admin whose token's flat role is lower passes the transport.
    required_role=Role.VIEWER,
    skip_namespace_authz=True,
    row_scoped=True,
    audit=False,  # reading receipts writes no audit row, as reading the audit log writes none
    # Never cut: `next` resumes after the page's last row, so a cut would skip the rows it
    # left out. A page past the budget is refused, naming `limit` to narrow.
    reply_shape=ReplyShape(kind="whole", narrow=("limit",)),
)


# A platform admin's read of the purges in a namespace's mirrors, which name documents by a
# keyed hash of their address in the mirror, for purging backups: decided by platform_admin
# alone, as it reads none of the namespace's own rows.
audit_mirror_purges = Operation(
    name="audit.mirror_purges",
    maturity="experimental",
    input_model=AuditMirrorPurgesInput,
    output_model=AuditListOutput,
    handler=handle_audit_mirror_purges,
    idempotent=True,
    required_role=Role.PLATFORM_ADMIN,
    skip_namespace_authz=True,
    audit=False,  # querying audit shouldn't itself flood the audit log
    # Past the read-only floor by its role alone, so it names the shape `audit.list` takes
    # by default: a reply past its budget drops rows from the end, and a replay reads on
    # from the cut.
    reply_shape=DEFAULT_SHAPE,
)


OPERATIONS: list[Operation] = [audit_list, audit_reads, audit_mirror_purges]
