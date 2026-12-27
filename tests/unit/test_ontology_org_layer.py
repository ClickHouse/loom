"""How a namespace's rows lay over its org layer's (`ontology_layers`): an org term
followed, copied, hidden or retired at the org, a seed relation the org hides, the org's own
rows at the org layer, shadowing by the namespace's spellings, the rows a vocabulary
compiles, the status a register stores over an org term, and the actions on one."""

from __future__ import annotations

import gc
import json
import tracemalloc
from functools import cache
from typing import Any

import pytest

from server.identity.domain import ontology_layers as layers
from server.identity.domain import type_tree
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


def test_a_namespace_s_use_of_a_seed_relation_the_org_hides_waits_for_the_org_to_show_it() -> None:
    """Fails when a namespace's own use of a seed relation (an accepted row that sets no
    relation field, as a starter writes) applies while the org hides the relation, or is
    lost once the org shows it again."""
    used = _row("blocks", "accepted", "relation_verb", description="Ours.")
    hidden = layers.merge_key(
        "relation_verb", "blocks", _row("blocks", "tombstoned_unused", "relation_verb"), used
    )
    assert hidden is not None and hidden.off_at_org == "hidden" and not hidden.applies
    assert (hidden.status, hidden.hidden) == ("tombstoned", False)
    shown = layers.merge_key(
        "relation_verb", "blocks", _row("blocks", "unused", "relation_verb"), used
    )
    assert shown is not None and shown.off_at_org is None and shown.applies
    assert shown.memory_facts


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


@pytest.mark.parametrize(
    "own",
    [
        _row("invoice", "follows", aliases=["receipt"]),
        _row("invoice", "accepted", description="Ours.", aliases=["bill", "receipt"]),
    ],
    ids=["follow", "copy"],
)
def test_an_org_alias_a_namespace_already_spells_for_another_org_term_is_shadowed(
    own: dict[str, Any],
) -> None:
    """Fails when a spelling the namespace added to an org term it follows or copies stays
    on another org term that later takes it too: one mention labelled as two types, while
    `org.reach` says the spelling is shadowed there."""
    org_rows = [INVOICE, _row("voucher", "accepted", aliases=["receipt"])]
    org = {(str(r["kind"]), str(r["name"])): r for r in org_rows}
    for terms in (
        layers.merge([own], org),
        layers.derive(layers.build_base(org_rows), [own]).terms,
    ):
        voucher, invoice = (
            terms.by_key[("entity_type", "voucher")],
            terms.by_key[("entity_type", "invoice")],
        )
        assert voucher.shadowed == ("receipt",) and voucher.applies
        assert invoice.shadowed == () and "receipt" in invoice.fields["aliases"]
    types = layers.derive(layers.build_base(org_rows), [own]).types
    assert types.resolve("receipts") == type_tree.TypeLookup("accepted", "invoice")


def test_a_seed_relations_copy_shadows_an_org_verb_its_name_folds_as() -> None:
    """Fails when a namespace's copy of a seed relation, which keeps the seed's name, does
    not shadow an org verb spelled the same in stored form."""
    org_rows = [_row("blocking", "accepted", kind="relation_verb", direction="out")]
    org = {("relation_verb", "blocking"): org_rows[0]}
    own = [_row("blocks", "accepted", kind="relation_verb", transitive=1)]
    terms = layers.merge(own, org)
    assert terms.by_key[("relation_verb", "blocking")].excluded
    assert dict(layers.derive(layers.build_base(org_rows), own).terms.by_key) == dict(terms.by_key)


def test_a_derive_over_the_org_base_is_the_merge_of_every_row() -> None:
    """Fails when a namespace's derive, which merges only its own keys over the org base
    and shadows only the inherited terms its spellings hit, reads a term otherwise than a
    merge of every row: a missed shadow, by an alias, a name or a verb's stored form, or a
    follow, copy or hide that keeps the org's term."""
    verb = {"kind": "relation_verb", "inverse": "managed_by", "direction": "out"}
    org_rows = [
        INVOICE,
        _row("receipt", "accepted"),
        _row("refund", "accepted", aliases=["chargeback"]),
        _row("vendor", "accepted", description="A supplier."),
        _row("contract", "tombstoned"),
        _row("manages", "accepted", **verb),
    ]
    own = [
        _row("customer", "accepted", aliases=["bill"]),
        _row("receipts", "accepted"),
        _row("refund", "follows", aliases=["payback"]),
        _row("vendor", "accepted", description="Our supplier."),
        _row("contract", "follows"),
        _row("managed", "accepted", kind="relation_verb", direction="out"),
    ]
    org = {(str(r["kind"]), str(r["name"])): r for r in org_rows}
    derived = layers.derive(layers.build_base(org_rows), own)
    assert dict(derived.terms.by_key) == dict(layers.merge(own, org).by_key)
    by_key = derived.terms.by_key
    assert by_key[("entity_type", "invoice")].shadowed == ("bill",)
    assert by_key[("entity_type", "receipt")].excluded
    assert by_key[("relation_verb", "manages")].excluded


@pytest.mark.parametrize(
    ("org_status", "kinds"), [("accepted", {"employee"}), ("tombstoned", set()), ("pending", set())]
)
def test_a_follows_spec_names_its_kind_only_while_the_org_type_applies(
    org_status: str, kinds: set[str]
) -> None:
    """Fails when a namespace's follow of an org type the org retired or holds pending
    names an entity kind there (`entity_kind`), as the store's kind reads leave it out."""
    spec = '{"key_pattern": "E-[0-9]+", "person": true}'
    base = layers.build_base([_row("employee", org_status)])
    snap = layers.derive(base, [_row("employee", "follows", entity_spec=spec)])
    assert set(snap.entity_kinds) == kinds and snap.unread_specs == ()


@cache
def _cap_base() -> layers.OrgBase:
    """The base of an org layer at its 5,000-term cap: 2,500 top-level entity types and
    2,500 verbs, each with 4 aliases."""
    rows = [
        _row(f"type_{i}", "accepted", aliases=[f"type{i}_alias{j}" for j in range(4)])
        for i in range(2_500)
    ]
    rows += [
        _row(
            f"verb_{i}",
            "accepted",
            kind="relation_verb",
            direction="out",
            aliases=[f"verb{i}_alias{j}" for j in range(4)],
        )
        for i in range(2_500)
    ]
    return layers.build_base(rows)


def test_a_namespace_with_rows_over_a_cap_sized_org_layer_keeps_one_snapshot_of_its_own() -> None:
    """Pins the memory a namespace snapshot costs over an org layer at its cap: a
    namespace with no row shares the base's snapshot, and one with a row derives the type
    tree, the link index, the relation map and the offer again over every term and keeps
    them, about 1.5 MiB. Fails when a derived snapshot keeps more than 2 MiB, or a
    namespace with no row keeps anything of its own."""
    base = _cap_base()
    own = [_row("widget", "accepted", aliases=["gizmo"])]
    layers.derive(base, own)  # the folds a derive memoises are kept by the process
    gc.collect()
    tracemalloc.start()
    try:
        derived = [layers.derive(base, own) for _ in range(4)]
        shared = [layers.derive(base, []) for _ in range(4)]
        gc.collect()
        kept, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert all(s is base.shared for s in shared)
    assert all("widget" in s.types.accepted for s in derived)
    assert kept / len(derived) < 2 * 2**20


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
    terms = layers.merge(own, org)
    out = {r["name"]: r["status"] for r in layers.delivered(rows, terms)}
    assert out == {"invoice": "accepted", "ledger": "accepted"}


def _delivered(org: list[dict[str, Any]], own: list[dict[str, Any]], read: list[dict[str, Any]]):
    """What the vocabulary compiles of the rows `read` (each with its namespace) over the
    merged view of every row of both layers, as the snapshot holds it."""
    terms = layers.derive(layers.build_base(org), own).terms
    return {r["name"]: r for r in layers.delivered(read, terms)}


def test_a_follow_with_code_refs_of_an_org_term_without_notes_delivers_the_orgs_fields() -> None:
    """Fails when the namespace's follow row (its code refs alone) is told as it is stored,
    with no description, parent type or aliases of the org's, or when it is told after the
    org retires the term."""
    org = [_row("invoice", "accepted", description="A bill.", aliases=["bill"], parent_type="doc")]
    follow = _row("invoice", "follows", code_refs=["r:a.py#Invoice"])
    read = [{**org[0], "namespace": ORG_LAYER}, {**follow, "namespace": "billing"}]
    told = _delivered(org, [follow], read)["invoice"]
    assert (told["status"], told["description"], told["aliases"]) == (
        "accepted",
        "A bill.",
        ["bill"],
    )
    assert (told["parent_type"], told["code_refs"]) == ("doc", ["r:a.py#Invoice"])
    retired = [{**org[0], "status": "tombstoned"}]
    read = [{**retired[0], "namespace": ORG_LAYER}, {**follow, "namespace": "billing"}]
    assert _delivered(retired, [follow], read) == {}


def test_a_spelling_an_own_term_without_notes_holds_is_not_told_of_the_org_term() -> None:
    """Fails when an org term is told with an alias a namespace term the read leaves out
    (it has no notes) shadows: the snapshot reads that alias as the namespace's."""
    org = [_row("invoice", "accepted", usage_notes="Net of tax.", aliases=["bill"])]
    mine = _row("bill", "accepted")
    read = [{**org[0], "namespace": ORG_LAYER}]
    assert _delivered(org, [mine], read)["invoice"]["aliases"] == []


def test_a_namespace_that_inherits_nothing_is_told_no_org_term() -> None:
    """Fails when a code namespace, whose snapshot holds no org term, compiles the org's."""
    org = [_row("invoice", "accepted", usage_notes="Net of tax.")]
    read = [{**org[0], "namespace": ORG_LAYER}, {**_row("ledger", "accepted"), "namespace": "c"}]
    out = layers.delivered(
        read, layers.derive(layers.build_base(), [_row("ledger", "accepted")]).terms
    )
    assert [r["name"] for r in out] == ["ledger"]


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
    # unless the namespace's own spelling shadows it there: it never applied here
    assert layers.follows_org({**filled, "aliases": ["receipt"]}, INVOICE, ("bill",))
    verb = _row("manages", "accepted", kind="relation_verb", inverse="managed_by")
    assert layers.follows_org({**verb, "inverse": ""}, verb, ("managed_by",))
    assert not layers.follows_org({**verb, "inverse": ""}, verb)
    stored = layers.as_follow(filled, INVOICE)
    assert (stored["description"], stored["aliases"]) == ("", ["receipt"])
    copy = _row("invoice", "accepted", description="Ours.")
    assert layers.followed_fill(INVOICE, copy) is copy


def test_an_org_derived_rule_is_a_shared_field() -> None:
    """Fails when a namespace's other rule over an org rule still follows it (the row then
    stores the follow and the org's rule is served), or when the org changing its rule
    leaves the inherited fields a copy is compared with as they were."""
    path = '[{"direction":"out","optional":false,"relation":"fixes"}]'
    rule = f'{{"path":{path},"project":""}}'
    org = _row("closes_chain", "accepted", kind="relation_verb", derived_json=rule)
    filled = layers.followed_fill(org, None)
    assert layers.follows_org(filled, org)
    other = rule.replace('"out"', '"in"')
    assert not layers.follows_org({**filled, "derived_json": other}, org)
    inherited = layers.inherited_fields("relation_verb", "closes_chain", org)
    assert inherited == {"derived": json.loads(rule)}
    moved = layers.inherited_fields("relation_verb", "closes_chain", {**org, "derived_json": other})
    assert moved == {"derived": json.loads(other)}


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
