"""The org vocabulary ops (`org_ontology`, `ops_org_ontology`): each is an org admin's,
reads no namespace grant, takes the identity every client sends without refusing it, runs
its namespace op in the org layer with only the fields it was sent, refuses what only a
namespace sets, and words a refusal of the namespace core for the org."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.errors import ValidationError
from server.identity.api import models_org_ontology as models
from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
from server.identity.app import org_ontology
from server.identity.domain.ontology_layers import ORG_LAYER
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME

ORG_OPS = (
    "org.apply_ontology",
    "org.export_ontology",
    "org.list_ontology",
    "org.plan_ontology",
    "org.register_ontology",
    "org.set_inherited_ontology",
)


@pytest.mark.parametrize("name", ORG_OPS)
def test_each_org_op_is_an_org_admins_and_reads_no_namespace_grant(name: str) -> None:
    op = OPERATIONS_BY_NAME[name]
    assert (op.required_role, op.skip_namespace_authz) == (Role.ORG_ADMIN, True)
    assert "namespace" not in op.input_model.model_fields


@pytest.mark.parametrize("name", [n for n in ORG_OPS if OPERATIONS_BY_NAME[n].audit])
def test_each_audited_org_op_files_its_row_under_no_namespace_as_the_org_layer(name: str) -> None:
    """Fails when an org row lands under the reserved namespace, which no audit read
    names, or reads as a namespace's own change."""
    op = OPERATIONS_BY_NAME[name]
    assert op.audit_namespace is not None and op.audit_namespace(None, {}) == "-"
    sent = {"org": "acme", "kind": "relation_verb", "name": "blocks"}
    extra = {
        "org.register_ontology": {},
        "org.set_inherited_ontology": {"action": "hide"},
        "org.apply_ontology": {"document": ""},
    }[name]
    inp = op.input_model.model_validate({**sent, **extra})
    answer = {"previous": None, "entry": {"status": "accepted"}, "applied": {}, "rows": []}
    assert op.audit_subject is not None and op.audit_subject(inp, answer)["layer"] == "org"


def test_an_org_input_takes_the_identity_every_client_sends() -> None:
    """Fails when the org input refuses the `namespace` and `agent` the SDKs and the
    dashboard send with every call."""
    sent = {"org": "acme", "namespace": "billing", "agent": "cli", "kind": "entity_type"}
    listed = models.OrgListOntologyInput.model_validate(sent)
    assert listed.org == "acme" and "namespace" not in listed.model_fields_set


def test_the_namespace_input_holds_only_the_fields_sent_in_the_org_layer() -> None:
    """Fails when a field the org call left out reaches the core as sent, which would
    replace the stored value with the default."""
    sent = models.OrgRegisterOntologyInput(
        org="acme", kind="entity_type", name="invoice", description="A bill.", dry_run=True
    )
    inner = org_ontology._namespace_input(NamespaceRegisterOntologyInput, sent, "dry_run")
    assert inner.namespace == ORG_LAYER
    assert inner.model_fields_set == {"org", "namespace", "kind", "name", "description"}


@pytest.mark.parametrize(
    ("field", "value", "said"),
    [
        ("code_refs", ["r:a.py#Invoice"], "code refs resolve per namespace"),
        ("entity", {"key_pattern": "INV-[0-9]+"}, "entity specs tie records stored per namespace"),
    ],
)
async def test_an_org_term_refuses_what_each_namespace_sets(
    field: str, value: Any, said: str
) -> None:
    sent = models.OrgRegisterOntologyInput(
        org="acme", kind="entity_type", name="invoice", **{field: value}
    )
    with pytest.raises(ValidationError) as refused:
        await org_ontology.handle_org_register_ontology(sent)
    assert refused.value.extra["reason"] == "org_field_not_allowed"
    assert refused.value.extra["field"] == field and refused.value.message.startswith(said)


async def test_a_refusal_of_the_core_is_worded_for_the_org() -> None:
    async def refuse() -> None:
        text = (
            f"invoice is not in {ORG_LAYER}; register it with namespace.register_ontology "
            f"or `loom ontology set invoice --namespace {ORG_LAYER}`"
        )
        raise ValidationError(text, reason="not_registered")

    with pytest.raises(ValidationError) as refused:
        await org_ontology._worded("acme", refuse())
    assert refused.value.message == (
        "invoice is not in org acme; register it with org.register_ontology or "
        "`loom ontology set invoice --scope org`"
    )


async def test_a_reach_links_only_the_namespaces_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reach offers to open a namespace the org admin's token cannot read, or
    reads the caller's reach once per list."""
    from server.auth import authz
    from server.identity.domain import ontology_reach

    asked: list[list[str]] = []

    async def readable(_org: str, names: Any, *, unverified: str) -> list[str]:
        asked.append(sorted(names))
        return ["payments"]

    monkeypatch.setattr(authz, "readable_among", readable)
    reached = ontology_reach.Reach(
        namespaces=3,
        copied=ontology_reach.Sample(1, ("payments",)),
        hidden=ontology_reach.Sample(2, ("ops", "support")),
    )
    wire = await org_ontology.wire_reach("acme", reached)
    assert [(n.namespace, n.can_open) for n in wire.copied.names] == [("payments", True)]
    assert [(n.namespace, n.can_open) for n in wire.hidden.names] == [
        ("ops", False),
        ("support", False),
    ]
    assert asked == [["ops", "payments", "support"]]
