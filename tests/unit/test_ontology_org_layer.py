"""How a namespace's rows lay over its org layer's (`ontology_layers`): an org term
followed, copied, hidden or retired at the org, a seed relation the org hides, the org's own
rows at the org layer, shadowing by the namespace's spellings, the rows a vocabulary
compiles, the status a register stores over an org term, and the actions on one."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain import ontology_layers as layers
from server.identity.domain.ontology_layers import ORG_LAYER, Moved, Refused


def _row(name: str, status: str, kind: str = "entity_type", **fields: Any) -> dict[str, Any]:
    return {
        "kind": kind,
        "name": name,
        "status": status,
        "description": "",
        "usage_notes": "",
        "cardinality": "",
        "transitive": 0,
        "parent_type": "",
        "inverse": "",
        "direction": "",
        "authority_class": "",
        "from_types": [],
        "to_types": [],
        "attributes": "[]",
        "aliases": [],
        "code_refs": [],
        "entity_spec": "",
        **fields,
    }


INVOICE = _row("invoice", "accepted", description="A bill sent to a customer.", aliases=["bill"])


def test_an_org_term_with_no_row_here_is_followed() -> None:
    t = layers.merge_key("entity_type", "invoice", INVOICE, None)
    assert t is not None
    assert (t.origin, t.status, t.copy_of, t.row) == ("org", "accepted", None, None)
    assert t.fields is INVOICE and t.inherited is INVOICE and t.applies


def test_a_follow_row_adds_its_own_fields_to_the_orgs() -> None:
    """Fails when a follow serves its own empty description over the org's, or loses the
    aliases and code refs the namespace adds."""
    own = _row("invoice", "follows", aliases=["receipt"], code_refs=["r:a.py#Invoice"])
    t = layers.merge_key("entity_type", "invoice", INVOICE, own)
    assert t is not None and t.copy_of is None and t.applies
    assert t.fields is not None
    assert t.fields["description"] == "A bill sent to a customer."
    assert t.fields["aliases"] == ["bill", "receipt"]
    assert (t.own_aliases, t.own_fields) == (("receipt",), ("code_refs", "aliases"))
    assert layers.layer_effect(t) == "follows"


def test_a_hidden_follow_applies_nowhere_and_a_copy_keeps_its_fields() -> None:
    hidden = layers.merge_key(
        "entity_type", "invoice", INVOICE, _row("invoice", "tombstoned_follows")
    )
    assert hidden is not None and hidden.hidden and not hidden.applies
    copy = _row("invoice", "accepted", description="Our own wording.")
    t = layers.merge_key("entity_type", "invoice", INVOICE, copy)
    assert t is not None and (t.copy_of, t.origin) == ("org", "org")
    assert t.fields is copy and layers.layer_effect(t) == "copies"


def test_a_term_the_org_retired() -> None:
    """Fails when an org term the org retired stays listed with no row here, when a follow
    of it applies, or when a former copy stops being the namespace's term."""
    retired = _row("invoice", "tombstoned")
    absent = layers.merge_key("entity_type", "invoice", retired, None)
    assert absent is not None and not absent.applies and not absent.listed
    followed = layers.merge_key("entity_type", "invoice", retired, _row("invoice", "follows"))
    assert followed is not None and followed.off_at_org == "retired" and followed.listed
    assert not followed.applies
    kept = layers.merge_key("entity_type", "invoice", retired, _row("invoice", "accepted"))
    assert kept is not None and kept.applies and kept.copy_of == "org"


def test_a_seed_relation_the_org_hides_applies_only_as_a_copy() -> None:
    org = _row("blocks", "tombstoned_unused", "relation_verb")
    off = layers.merge_key("relation_verb", "blocks", org, None)
    assert off is not None and off.off_at_org == "hidden" and not off.applies
    copy = _row("blocks", "accepted", "relation_verb", inverse="blocked_by")
    kept = layers.merge_key("relation_verb", "blocks", org, copy)
    assert kept is not None and kept.org_hidden and kept.applies


def test_at_the_org_layer_its_rows_are_its_own_terms() -> None:
    terms = layers.merge([INVOICE], layer="org")
    t = terms.get("entity_type", "invoice")
    assert t is not None and (t.origin, t.inherited) == ("namespace", None)


def test_a_namespace_spelling_shadows_an_org_alias_and_an_org_name() -> None:
    """Fails when an org term keeps a spelling a namespace term holds, which would label
    one mention as two types, or when shadowing refuses rather than settles."""
    own = [_row("customer", "accepted", aliases=["bill"]), _row("receipt", "accepted")]
    org = {
        ("entity_type", "invoice"): INVOICE,
        ("entity_type", "receipt"): _row("receipt", "accepted"),
    }
    terms = layers.merge([own[0]], org)
    invoice = terms.get("entity_type", "invoice")
    assert invoice is not None and invoice.shadowed == ("bill",) and invoice.applies
    assert invoice.fields is not None and invoice.fields["aliases"] == []
    terms = layers.merge([own[0], _row("receipts", "accepted")], org)
    receipt = terms.get("entity_type", "receipt")
    assert receipt is not None and receipt.excluded and not receipt.applies
    warned = layers.term_warnings(layers.derive(layers.build_base(org.values()), own))
    assert [code for code, _ in warned[("entity_type", "invoice")]] == ["alias_shadowed"]


def test_split_and_delivered_read_the_org_rows_by_their_namespace() -> None:
    """Fails when the vocabulary compiles a hidden org term, or a followed one at its own
    stored status rather than accepted."""
    rows = [
        {**INVOICE, "namespace": ORG_LAYER},
        {**_row("refund", "accepted"), "namespace": ORG_LAYER},
        {**_row("refund", "tombstoned_follows"), "namespace": "billing"},
        {**_row("ledger", "accepted"), "namespace": "billing"},
    ]
    own, org = layers.split(rows)
    assert [r["name"] for r in own] == ["refund", "ledger"]
    assert set(org) == {("entity_type", "invoice"), ("entity_type", "refund")}
    out = {r["name"]: r["status"] for r in layers.delivered(rows)}
    assert out == {"invoice": "accepted", "ledger": "accepted"}


def test_at_the_org_layer_every_row_read_is_the_scopes() -> None:
    """Fails when the org list reads its own rows as an org layer above it, which leaves
    the org's terms out of its own list."""
    rows = [{**INVOICE, "namespace": ORG_LAYER}]
    assert layers.split(rows, layer="org") == (rows, {})


def test_a_namespace_with_no_row_shares_its_orgs_snapshot() -> None:
    base = layers.build_base([INVOICE], fingerprint=7)
    assert layers.derive(base, []) is base.shared
    assert base.shared.org_layer and base.fingerprint == 7
    assert "invoice" in base.shared.types.accepted


@pytest.mark.parametrize(
    ("stored", "sent", "follows", "org_status", "status"),
    [
        (None, None, True, "accepted", "follows"),
        (None, None, False, "accepted", "accepted"),
        (None, None, False, "pending", "pending"),
        ("follows", None, False, "accepted", "accepted"),
        ("accepted", None, True, "accepted", "follows"),
        ("tombstoned_follows", None, False, "accepted", "tombstoned"),
        ("tombstoned", None, True, "accepted", "tombstoned_follows"),
        ("follows", "pending", True, "accepted", "pending"),
        (None, "tombstoned", True, "accepted", Refused("inherited_term", "hide")),
        ("tombstoned_follows", "accepted", True, "accepted", Refused("inherited_term", "show")),
    ],
)
def test_a_register_over_an_org_term_follows_or_copies(
    stored: str | None, sent: Any, follows: bool, org_status: str, status: Any
) -> None:
    got = layers.register_org_status(stored, sent, follows=follows, org_status=org_status)
    assert got == status


def test_a_row_follows_the_org_while_its_shared_fields_are_the_orgs() -> None:
    filled = layers.followed_fill(INVOICE, _row("invoice", "follows", aliases=["receipt"]))
    assert layers.follows_org(filled, INVOICE)
    assert not layers.follows_org({**filled, "description": "Ours."}, INVOICE)
    # removing an org alias is a copy
    assert not layers.follows_org({**filled, "aliases": ["receipt"]}, INVOICE)
    stored = layers.as_follow(filled, INVOICE)
    assert (stored["description"], stored["aliases"]) == ("", ["receipt"])
    copy = _row("invoice", "accepted", description="Ours.")
    assert layers.followed_fill(INVOICE, copy) is copy


@pytest.mark.parametrize(
    ("own", "action", "moved"),
    [
        (None, "hide", Moved("tombstoned_follows")),
        ("follows", "hide", Moved("tombstoned_follows")),
        ("tombstoned_follows", "hide", None),
        ("tombstoned_follows", "show", Moved("follows")),
        ("accepted", "follow", Moved("follows", follow=True)),
        ("follows", "follow", Refused("not_copied")),
        (None, "show", Refused("not_hidden")),
        (None, "use_for_memory_facts", Refused("memory_facts_seed_only")),
    ],
)
def test_each_action_on_an_org_term(own: str | None, action: Any, moved: Any) -> None:
    term = layers.merge_key(
        "entity_type", "invoice", INVOICE, _row("invoice", own) if own else None
    )
    assert term is not None
    assert layers.transition(term, action) == moved


def test_at_the_org_layer_a_seed_relations_follow_is_stored_unused() -> None:
    """Fails when the org layer stores `follows`, which says follow the org there."""
    term = layers.merge_key(
        "relation_verb",
        "blocks",
        None,
        _row("blocks", "tombstoned_unused", "relation_verb"),
        layer="org",
    )
    assert term is not None
    assert layers.transition(term, "show", layer="org") == Moved("unused")
    assert layers.register_status(None, None, layer="org") == "unused"


def test_an_org_term_refuses_the_fields_each_namespace_sets() -> None:
    assert set(layers.ORG_FIELD_REFUSED) == {"code_refs", "entity"}
