"""The org's vocabulary operations: the terms every namespace of the org inherits, which
an org admin registers, lists, exports and applies from a file, and the org's use and
hiding of the seed relations. Wire models are in models_org_ontology.py."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from server.identity.api.models_ontology_files import NamespaceExportOntologyOutput
from server.identity.api.models_org_ontology import (
    OrgApplyOntologyInput,
    OrgApplyOntologyOutput,
    OrgExportOntologyInput,
    OrgListOntologyInput,
    OrgListOntologyOutput,
    OrgPlanOntologyInput,
    OrgPlanOntologyOutput,
    OrgRegisterOntologyInput,
    OrgRegisterOntologyOutput,
    OrgSetInheritedOntologyInput,
    OrgSetInheritedOntologyOutput,
)
from server.identity.app.namespace_ontology import register_audit_subject
from server.identity.app.ontology_inherited import set_inherited_audit_subject
from server.identity.app.ontology_plan_apply import apply_audit_subject
from server.identity.app.org_ontology import (
    handle_org_apply_ontology,
    handle_org_export_ontology,
    handle_org_list_ontology,
    handle_org_plan_ontology,
    handle_org_register_ontology,
    handle_org_set_inherited_ontology,
)
from server.identity.domain.ontology_layers import ORG_LAYER
from server.operations.base import Operation, Role
from server.operations.reply_shape import OFFSET, ReplyShape


def _org_subject(subject: Any) -> Any:
    """The namespace op's audit subject of an org op's input, which names no namespace:
    read as the org layer's, which the subject records as `layer: org`. An input that can
    be a dry run records whether it was (`dry_run`), so the Audit log reads a preview as
    one and a term's history leaves it out."""

    def subject_of(input: Any, response: dict[str, Any]) -> dict[str, Any]:
        scoped = SimpleNamespace(**dict(input), namespace=ORG_LAYER)
        out: dict[str, Any] = subject(scoped, response)
        if hasattr(input, "dry_run"):
            out.setdefault("dry_run", bool(input.dry_run))
        return {**out, "layer": "org"}

    return subject_of


def org_audit_namespace(_input: Any, _response: Any) -> str:
    """Where an org op's audit row is filed: under no namespace (`-`), as every org row is;
    a namespace's audit read merges the org layer's vocabulary rows
    (`audit.ORG_ONTOLOGY_EVENTS`)."""
    return "-"


# Org-wide: the org admin of the org named, never a namespace's admin.
org_register_ontology = Operation(
    name="org.register_ontology",
    maturity="experimental",
    input_model=OrgRegisterOntologyInput,
    output_model=OrgRegisterOntologyOutput,
    handler=handle_org_register_ontology,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    # dry runs included: a preview of a change is recorded as one
    audit=True,
    audit_subject=_org_subject(register_audit_subject),
    audit_namespace=org_audit_namespace,
    skip_namespace_authz=True,
)

org_list_ontology = Operation(
    name="org.list_ontology",
    maturity="experimental",
    input_model=OrgListOntologyInput,
    output_model=OrgListOntologyOutput,
    handler=handle_org_list_ontology,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=False,
    skip_namespace_authz=True,
    # An org admin's agent reads it over MCP as namespace.list_ontology: a reply past its
    # budget drops entries from the end, and a replay reads on from the cut.
    reply_shape=ReplyShape(kind="items", paths=("entries",), resume=OFFSET),
)

org_set_inherited_ontology = Operation(
    name="org.set_inherited_ontology",
    maturity="experimental",
    input_model=OrgSetInheritedOntologyInput,
    output_model=OrgSetInheritedOntologyOutput,
    handler=handle_org_set_inherited_ontology,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=True,
    audit_subject=_org_subject(set_inherited_audit_subject),
    audit_namespace=org_audit_namespace,
    skip_namespace_authz=True,
)

org_export_ontology = Operation(
    name="org.export_ontology",
    maturity="experimental",
    input_model=OrgExportOntologyInput,
    output_model=NamespaceExportOntologyOutput,
    handler=handle_org_export_ontology,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=False,
    skip_namespace_authz=True,
    # As namespace.export_ontology: a reply past its budget cuts the document, and a
    # replay reads it on from the cut, the pages joined being the file.
    reply_shape=ReplyShape(kind="ranges", paths=("document",), resume=OFFSET),
)

org_plan_ontology = Operation(
    name="org.plan_ontology",
    maturity="experimental",
    input_model=OrgPlanOntologyInput,
    output_model=OrgPlanOntologyOutput,
    handler=handle_org_plan_ontology,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=False,
    skip_namespace_authz=True,
    # As namespace.plan_ontology: an apply sent the plan's `expect` writes what the plan
    # previewed, so one past the reply budget is refused, never cut.
    reply_shape=ReplyShape(kind="whole", narrow=("only",)),
)

org_apply_ontology = Operation(
    name="org.apply_ontology",
    maturity="experimental",
    input_model=OrgApplyOntologyInput,
    output_model=OrgApplyOntologyOutput,
    handler=handle_org_apply_ontology,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=True,
    audit_subject=_org_subject(apply_audit_subject),
    audit_namespace=org_audit_namespace,
    skip_namespace_authz=True,
)

OPERATIONS: list[Operation] = [
    org_register_ontology,
    org_list_ontology,
    org_set_inherited_ontology,
    org_export_ontology,
    org_plan_ontology,
    org_apply_ontology,
]
