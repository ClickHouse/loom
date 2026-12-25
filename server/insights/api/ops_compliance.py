"""The `compliance` operations the registry serves; wire models are in models_compliance.py."""

from __future__ import annotations

from server.insights.api.models_compliance import ComplianceExportInput, ComplianceExportOutput
from server.insights.app.compliance import handle_compliance_export
from server.operations.base import Operation, Role

compliance_export = Operation(
    name="compliance.export",
    maturity="experimental",
    input_model=ComplianceExportInput,
    output_model=ComplianceExportOutput,
    handler=handle_compliance_export,
    idempotent=True,
    # No replay: the plan is a read under the caller's access now, and names whether an
    # export of the org is running.
    replays=False,
    # The gate: org admin of the input's org, or platform admin for any org.
    required_role=Role.ORG_ADMIN,
    # An org-level read: each section scopes itself to what the caller's reads return.
    skip_namespace_authz=True,
    # The stream route writes the export's audit rows; a plan writes none.
    audit=False,
    # The estimate counts each section's rows over a window of up to 1096 days.
    client_timeout_s=120,
)

OPERATIONS: list[Operation] = [compliance_export]
