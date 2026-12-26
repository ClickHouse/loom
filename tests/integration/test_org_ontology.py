"""The org layer over HTTP against the real table: an org term reaches every namespace of
the org, which follows it, adds its own alias, copies it, hides it or follows it again; an
org change answers where it reaches before it is saved; a namespace spelling shadows the
org's; a term the org retires leaves the namespaces that follow it; the org list counts
where each term is copied and hidden; an org document plans and applies in the org layer;
what only a namespace sets is refused; and only an org admin reaches the org ops."""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from tests.integration._payloads import _post
from tests.integration._resources import unique_org


class _Org:
    def __init__(self, url: str, mint: Any) -> None:
        tag = uuid.uuid4().hex[:8]
        self.url, self.org = url, unique_org("orgvocab")
        self.namespaces = [f"billing-{tag}", f"payments-{tag}"]
        self.admin = mint(
            org=self.org, namespaces=["*"], roles=["org_admin", "admin"], subject=f"ada-{tag}"
        )
        self.ns_admin = mint(
            org=self.org, namespaces=self.namespaces, roles=["admin"], subject=f"nat-{tag}"
        )

    def ask(self, op: str, token: str | None = None, **body: Any) -> httpx.Response:
        return _post(self.url, token or self.admin, op, {"org": self.org, **body})

    def ok(self, op: str, **body: Any) -> dict[str, Any]:
        r = self.ask(op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    def terms(self, ns: str, **body: Any) -> dict[str, dict[str, Any]]:
        out = self.ok("namespace.list_ontology", namespace=ns, kind="entity_type", **body)
        return {e["name"]: e for e in out["entries"]}

    def org_terms(self, **body: Any) -> dict[str, dict[str, Any]]:
        out = self.ok("org.list_ontology", kind="entity_type", **body)
        return {e["name"]: e for e in out["entries"]}


def test_an_org_term_reaches_every_namespace_which_follows_copies_or_hides_it(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = _Org(control_plane_url, mint_test_token)
    billing, payments = org.namespaces
    # Each namespace holds a term of its own, so it counts as one of the org's.
    for ns in org.namespaces:
        org.ok("namespace.register_ontology", namespace=ns, kind="entity_type", name="ledger")

    tried = org.ok(
        "org.register_ontology",
        kind="entity_type",
        name="invoice",
        description="A bill sent to a customer.",
        aliases=["bill"],
        usage_notes="Use for issued bills.",
        dry_run=True,
    )
    assert tried["dry_run"] is True and tried["reach"]["namespaces"] == 2
    assert "invoice" not in org.terms(billing)

    saved = org.ok(
        "org.register_ontology",
        kind="entity_type",
        name="invoice",
        description="A bill sent to a customer.",
        aliases=["bill"],
        usage_notes="Use for issued bills.",
    )
    assert saved["entry"]["origin"] == "namespace" and saved["namespace"] == "_org"
    listed = org.org_terms()
    assert listed["invoice"]["origin"] == "org"

    # Inherited: served with the org's fields, no row of the namespace's own.
    inherited = org.terms(billing)["invoice"]
    assert (inherited["origin"], inherited["copy_of"], inherited["status"]) == (
        "org",
        None,
        "accepted",
    )
    assert inherited["description"] == "A bill sent to a customer."
    assert inherited["aliases"] == ["bill"] and inherited["sha256"] == "absent"

    # An alias of its own keeps it following; a description of its own copies it.
    org.ok(
        "namespace.register_ontology",
        namespace=billing,
        kind="entity_type",
        name="invoice",
        aliases=["bill", "receipt"],
        if_match_sha256="absent",
    )
    followed = org.terms(billing)["invoice"]
    assert followed["copy_of"] is None and followed["own_aliases"] == ["receipt"]
    org.ok(
        "namespace.register_ontology",
        namespace=payments,
        kind="entity_type",
        name="invoice",
        description="A payment request.",
    )
    copied = org.terms(payments)["invoice"]
    assert (copied["copy_of"], copied["description"]) == ("org", "A payment request.")

    # An org change reaches the follow, never the copy.
    org.ok(
        "org.register_ontology",
        kind="entity_type",
        name="invoice",
        description="A bill we issue.",
    )
    assert org.terms(billing)["invoice"]["description"] == "A bill we issue."
    assert org.terms(payments)["invoice"]["description"] == "A payment request."

    reach = org.org_terms(with_reach=True)["invoice"]
    assert reach["copied_in"]["total"] == 1 and reach["hidden_in"]["total"] == 0

    # Hide, then follow the org again.
    hid = org.ok(
        "namespace.set_inherited_ontology",
        namespace=billing,
        kind="entity_type",
        name="invoice",
        action="hide",
    )
    assert hid["entry"]["hidden"] is True
    assert org.terms(billing, status="accepted").get("invoice") is None
    org.ok(
        "namespace.set_inherited_ontology",
        namespace=payments,
        kind="entity_type",
        name="invoice",
        action="follow",
    )
    assert org.terms(payments)["invoice"]["description"] == "A bill we issue."

    # A term the org retires leaves the namespaces that follow it.
    org.ok("org.register_ontology", kind="entity_type", name="invoice", status="tombstoned")
    assert org.terms(payments, status="accepted").get("invoice") is None


def test_a_namespace_spelling_shadows_the_orgs_and_is_never_refused(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = _Org(control_plane_url, mint_test_token)
    billing = org.namespaces[0]
    org.ok("namespace.register_ontology", namespace=billing, kind="entity_type", name="bill")
    org.ok("org.register_ontology", kind="entity_type", name="invoice", aliases=["bill"])
    invoice = org.terms(billing)["invoice"]
    assert invoice["shadowed_spellings"] == ["bill"] and "bill" not in invoice["aliases"]
    assert any(w["code"] == "alias_shadowed" for w in invoice["warnings"])


def test_an_org_document_plans_and_applies_in_the_org_layer(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = _Org(control_plane_url, mint_test_token)
    for ns in org.namespaces:
        org.ok("namespace.register_ontology", namespace=ns, kind="entity_type", name="ledger")
    document = (
        "format: loom-ontology/1\n"
        "terms:\n"
        "  - kind: entity_type\n"
        "    name: contract\n"
        "    description: A signed agreement.\n"
    )
    plan = org.ok("org.plan_ontology", document=document)
    # the org layer holds no type, but extraction runs in namespaces: the reach says where
    # a type is a namespace's first, and the plan names no first type of its own
    assert plan["first_types"] is None
    [row] = [r for r in plan["rows"] if r["action"] == "add"]
    assert (
        row["name"] == "contract" and "Extraction offers it in 2 namespaces." in row["reach_lines"]
    )
    applied = org.ok("org.apply_ontology", document=document, expect=plan["expect"])
    assert applied["applied"]["written"] == 1 and applied["reach"]["namespaces"] == 2
    assert org.terms(org.namespaces[0])["contract"]["origin"] == "org"
    exported = org.ok("org.export_ontology", format="yaml")
    assert "contract" in exported["document"]


def test_an_org_term_refuses_code_refs_and_only_an_org_admin_reaches_it(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = _Org(control_plane_url, mint_test_token)
    refused = org.ask(
        "org.register_ontology", kind="entity_type", name="invoice", code_refs=["r:a.py#I"]
    )
    assert refused.status_code == 422
    assert refused.json()["detail"]["reason"] == "org_field_not_allowed"
    denied = org.ask("org.list_ontology", token=org.ns_admin, namespace=org.namespaces[0])
    assert denied.status_code == 403
