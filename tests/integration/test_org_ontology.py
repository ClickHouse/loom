"""The org layer over HTTP against the real table: an org term reaches every namespace of
the org, which follows it, adds its own alias, copies it, hides it or follows it again; an
org change answers where it reaches before it is saved; a namespace spelling shadows the
org's; a term the org retires leaves the namespaces that follow it; the org list counts
where each term is copied, hidden and shadowed, a seed relation's spellings included, as
its dry run does; a namespace lists a seed relation the org hides as off at the org, with
the org's version, and refuses every action on it; an org document plans and applies in
the org layer, again over the terms it leaves as they are, and its reach names the
namespace terms its aliases shadow; what only a namespace sets is refused; and only an org
admin reaches the org ops."""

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
    assert saved["entry"]["origin"] == "org" and saved["namespace"] == "_org"
    # The dry run answered the term the save stored, and that it wrote nothing.
    assert (tried["sha256"], tried["layer_effect"], tried["written"]) == (
        saved["sha256"],
        saved["layer_effect"],
        False,
    )
    assert saved["written"] is True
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


def test_the_org_list_names_a_follow_of_one_org_term_that_shadows_another(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when the list's reach, which takes every org term as a candidate, leaves a
    namespace's follow of one org term out of every term's shadows rather than its own
    term's alone: billing follows invoice with the alias `receipt`, then the org names a
    term `receipt`."""
    org = _Org(control_plane_url, mint_test_token)
    billing = org.namespaces[0]
    org.ok("org.register_ontology", kind="entity_type", name="invoice")
    org.ok(
        "namespace.register_ontology",
        namespace=billing,
        kind="entity_type",
        name="invoice",
        aliases=["receipt"],
        if_match_sha256="absent",
    )
    org.ok("org.register_ontology", kind="entity_type", name="receipt")
    listed = org.org_terms(with_reach=True)
    shadowed = listed["receipt"]["shadowed_in"]
    assert [n["namespace"] for n in shadowed["names"]] == [billing]
    assert listed["invoice"]["shadowed_in"]["total"] == 0


def test_the_org_list_reaches_a_seed_relation_as_its_dry_run_does(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when the list's reach of a seed relation the org uses reads the org row, which
    stores none of the seed's spellings: billing hides `references` and names an entity
    type after its alias `related_to`, which the relation's set_inherited dry run counts as
    a shadow."""
    org = _Org(control_plane_url, mint_test_token)
    billing = org.namespaces[0]
    seed = {"kind": "relation_verb", "name": "references"}
    org.ok("org.set_inherited_ontology", **seed, action="use_for_memory_facts")
    org.ok("namespace.set_inherited_ontology", namespace=billing, **seed, action="hide")
    org.ok("namespace.register_ontology", namespace=billing, kind="entity_type", name="related_to")
    dry = org.ok(
        "org.set_inherited_ontology", **seed, action="stop_using_for_memory_facts", dry_run=True
    )
    assert dry["reach"]["shadowed"] == [{"namespace": billing, "spelling": "related_to"}]
    listed = org.ok(
        "org.list_ontology", kind="relation_verb", names=["references"], with_reach=True
    )
    [entry] = listed["entries"]
    assert [n["namespace"] for n in entry["shadowed_in"]["names"]] == [billing]
    assert [n["namespace"] for n in entry["hidden_in"]["names"]] == [billing]


def test_a_seed_relation_the_org_hides_is_listed_off_and_refuses_every_action(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when a namespace lists a seed relation the org hides, which it stores no row
    of, with no org version or without `off_at_org`, so Structure names no last change on
    its row and offers its actions, or when an action sent over it is taken: it applies
    nowhere there until an org admin shows it. A register that sends back its listed
    status is told to leave it out, which stores the namespace's fields and answers the
    term as the list serves it before and after."""
    org = _Org(control_plane_url, mint_test_token)
    billing = org.namespaces[0]
    seed = {"kind": "relation_verb", "name": "blocks"}
    org.ok("org.set_inherited_ontology", **seed, action="hide")
    read = {"namespace": billing, "kind": "relation_verb", "names": ["blocks"], "status": None}
    listed = org.ok("namespace.list_ontology", **read)
    [entry] = listed["entries"]
    assert (entry["origin"], entry["sha256"], entry["off_at_org"]) == ("seed", "absent", "hidden")
    assert entry["inherited_updated_by"] and entry["inherited_updated_at"]
    for action in ("hide", "use_for_memory_facts"):
        refused = org.ask(
            "namespace.set_inherited_ontology",
            namespace=billing,
            **seed,
            action=action,
            if_match_inherited_sha256=entry["inherited_sha256"],
        )
        assert refused.status_code == 422, refused.text[:400]
        assert refused.json()["detail"]["reason"] == "not_inherited"
    assert org.ok("namespace.list_ontology", **read)["entries"] == listed["entries"]
    # A register that sends back the status listed for the org's hide asks for a hide here:
    # it is told to leave the status out, and without it stores the namespace's fields.
    register = {"namespace": billing, **seed, "description": "Ours."}
    refused = org.ask("namespace.register_ontology", **register, status="tombstoned")
    assert refused.status_code == 422, refused.text[:400]
    detail = refused.json()["detail"]
    assert detail["reason"] == "inherited_term"
    assert "leave status out" in detail["message"] and "org.set_inherited" in detail["message"]
    answer = org.ok("namespace.register_ontology", **register)
    [saved] = org.ok("namespace.list_ontology", **read)["entries"]
    assert (saved["description"], saved["off_at_org"]) == ("Ours.", "hidden")
    assert (answer["previous"], answer["entry"]) == (entry, saved)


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


def test_an_org_apply_over_terms_it_leaves_as_they_are_answers_each_row(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when an org apply that keeps a term as it is answers 500 after it wrote, as
    when a file is applied to an org layer that holds its terms, or applied again."""
    org = _Org(control_plane_url, mint_test_token)
    vendor = "  - kind: entity_type\n    name: vendor\n    description: A supplier.\n"
    contract = "  - kind: entity_type\n    name: contract\n    description: An agreement.\n"
    head = "format: loom-ontology/1\nterms:\n"
    org.ok("org.apply_ontology", document=head + vendor)
    applied = org.ok("org.apply_ontology", document=head + vendor + contract)
    rows = {r["name"]: r for r in applied["rows"] if r["kind"] == "entity_type"}
    assert (rows["contract"]["action"], rows["vendor"]["action"]) == ("add", "same")
    assert rows["vendor"]["reach_lines"] == [] and applied["applied"]["written"] == 1
    again = org.ok("org.apply_ontology", document=head + vendor + contract)
    assert again["applied"]["written"] == 0 and again["reach"] is None
    assert {r["action"] for r in again["rows"] if r["kind"] == "entity_type"} == {"same"}


def test_an_org_plan_names_a_namespace_term_spelled_as_an_alias_it_adds(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when an org plan checks only each term's name for shadowing, so a namespace
    term spelled as an alias the file adds goes unnamed, though a dry run names it."""
    org = _Org(control_plane_url, mint_test_token)
    billing = org.namespaces[0]
    org.ok("namespace.register_ontology", namespace=billing, kind="entity_type", name="bill")
    document = (
        "format: loom-ontology/1\n"
        "terms:\n"
        "  - kind: entity_type\n"
        "    name: invoice\n"
        "    aliases: [bill]\n"
    )
    plan = org.ok("org.plan_ontology", document=document)
    [row] = [r for r in plan["rows"] if r["name"] == "invoice"]
    assert f"Alias bill shadowed in {billing}." in row["reach_lines"]
    assert plan["reach"]["shadowed"] == [{"namespace": billing, "spelling": "bill"}]


def test_a_namespace_export_of_org_terms_plans_back_same_and_a_stale_org_read_is_refused(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when an export writes a follow of an org term as the namespace's own term,
    which applied back makes a copy later org changes no longer reach, or when a save sent
    over an org term read before an org change lands as a copy."""
    org = _Org(control_plane_url, mint_test_token)
    billing = org.namespaces[0]
    for name in ("invoice", "refund", "vendor"):
        org.ok("org.register_ontology", kind="entity_type", name=name, description=f"The {name}.")
    org.ok(
        "namespace.register_ontology",
        namespace=billing,
        kind="entity_type",
        name="invoice",
        aliases=["receipt"],
    )
    org.ok(
        "namespace.register_ontology",
        namespace=billing,
        kind="entity_type",
        name="refund",
        description="Our refund.",
    )
    org.ok(
        "namespace.set_inherited_ontology",
        namespace=billing,
        kind="entity_type",
        name="vendor",
        action="hide",
    )
    exported = org.ok("namespace.export_ontology", namespace=billing)["document"]
    for line in ("follow: org", "copy_of: org", "hide: org"):
        assert line in exported
    plan = org.ok("namespace.plan_ontology", namespace=billing, document=exported)
    assert plan["totals"] == {"same": 3}

    read = org.terms(billing)["invoice"]
    org.ok("org.register_ontology", kind="entity_type", name="invoice", description="A bill.")
    refused = org.ask(
        "namespace.register_ontology",
        namespace=billing,
        kind="entity_type",
        name="invoice",
        aliases=["receipt", "slip"],
        if_match_sha256=read["sha256"],
        if_match_inherited_sha256=read["inherited_sha256"],
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["reason"] == "inherited_entry_moved"
    assert org.terms(billing)["invoice"]["copy_of"] is None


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
