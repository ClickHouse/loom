"""Where an org change reaches (`ontology_reach`) and its sentences
(`ontology_reach_text`): the namespaces that copy or hide a term, which the change leaves
alone, the spellings a namespace term shadows, the first entity type and the extraction
offer passed, and each sentence said only when its count is nonzero."""

from __future__ import annotations

from server.identity.domain import ontology_reach, ontology_reach_text
from server.identity.domain.ontology_offer import OFFERED_ONTOLOGY_NAMES
from server.identity.domain.ontology_reach import (
    Candidate,
    HeldSpelling,
    LostParent,
    Reach,
    Sample,
    Shadowed,
)

NAMESPACES = ("billing", "payments", "support", "ops")
INVOICE = Candidate(
    "entity_type", "invoice", "change", ("invoice", "bill"), usage_notes=True, offered=True
)


def _held(
    namespace: str, spelling: str, kind: str = "entity_type", name: str = "x"
) -> HeldSpelling:
    """A spelling `namespace` holds in its row of (`kind`, `name`), a term of its own by
    default."""
    return HeldSpelling(namespace, kind, name, spelling, kind == "relation_verb")


def _terms(
    kind: str = "entity_type", name: str = "invoice", **counts: tuple[str, ...]
) -> list[dict[str, object]]:
    row: dict[str, object] = {"kind": kind, "name": name}
    for what in ("copied", "hidden", "pinned"):
        names = counts.get(what, ())
        row[what], row[f"{what}_n"] = list(names), len(names)
    return [row]


def test_a_copy_or_a_hide_keeps_a_namespace_out_of_the_change() -> None:
    """Fails when a namespace that copies or hides the term counts as one the change
    delivers to or offers in."""
    reached = ontology_reach.reach(
        [INVOICE], _terms(copied=("payments",), hidden=("ops",)), NAMESPACES
    )
    assert (reached.namespaces, reached.copied, reached.hidden) == (
        4,
        Sample(1, ("payments",)),
        Sample(1, ("ops",)),
    )
    assert (reached.delivered_in, reached.offered_in) == (2, 2)
    assert reached.per_term[("entity_type", "invoice")].copied.names == ("payments",)


def test_a_retire_delivers_and_offers_nothing() -> None:
    retire = Candidate("entity_type", "invoice", "retire", ("invoice",), usage_notes=True)
    reached = ontology_reach.reach([retire], _terms(), NAMESPACES)
    assert (reached.delivered_in, reached.offered_in) == (0, 0)


def test_shadows_are_the_namespace_spellings_that_fold_as_a_candidates() -> None:
    """Fails when a spelling that folds as an alias (plural, case) is not a shadow, or one
    that folds as none is."""
    hits = ontology_reach.shadow_hits([INVOICE], [(False, "Bills"), (False, "receipt")])
    assert hits.spellings == {"Bills"}
    reached = ontology_reach.reach([INVOICE], _terms(), NAMESPACES, shadows=[_held("ops", "BILL")])
    assert reached.shadowed == (Shadowed("ops", "BILL"),)


def test_a_verb_shadowed_only_in_stored_form_is_counted_for_the_verb() -> None:
    """Fails when a namespace verb that folds as the org verb only in stored form
    (`managed` and `manages`, both stored `manage`) is found as a hit but dropped from the
    reach, while the namespace's snapshot drops the org's spelling there; or when a type's
    spelling is matched in stored form."""
    manages = Candidate("relation_verb", "manages", "change", ("manages",))
    hits = ontology_reach.shadow_hits([manages], [(True, "managed"), (False, "managed")])
    assert hits.spellings == {"managed"}
    reached = ontology_reach.reach(
        [manages],
        [],
        NAMESPACES,
        shadows=[_held("ops", "managed", "relation_verb"), _held("billing", "managed")],
    )
    # `managed` takes the verb's own name there, not an alias
    taken = (Shadowed("ops", "managed", name=True),)
    assert reached.shadowed == taken
    assert reached.per_term[("relation_verb", "manages")].shadowed == taken


def test_a_namespaces_row_of_one_candidate_shadows_another_in_the_same_reach() -> None:
    """Fails when a namespace's follow or copy of one changed term is dropped from every
    candidate's shadows, as when every candidate key was skipped, rather than from its own
    term's alone: ops follows invoice and adds the alias `receipt`, the name of the org's
    receipt; billing copies invoice."""
    receipt = Candidate("entity_type", "receipt", "change", ("receipt",))
    held = [
        _held("ops", "receipt", name="invoice"),
        _held("billing", "invoice", name="invoice"),
        _held("billing", "bill", name="invoice"),
    ]
    reached = ontology_reach.reach([INVOICE, receipt], [], NAMESPACES, shadows=held)
    assert reached.per_term[("entity_type", "receipt")].shadowed == (
        Shadowed("ops", "receipt", name=True),
    )
    assert reached.per_term[("entity_type", "invoice")].shadowed == ()
    assert reached.shadowed == (Shadowed("ops", "receipt", name=True),)


def test_the_shadows_read_leaves_out_a_spelling_of_the_one_candidate_its_row_holds() -> None:
    """Fails when the read keeps a row of a candidate that holds a spelling folding as
    that candidate's alone (every copy of a term holds the term's spellings, so a reach of
    every org term read a row per copy and spelling), or leaves out one that may shadow
    another candidate: a spelling two candidates fold as (a plan that retires invoice and
    gives `bill` to vendor), and one a row of another kind holds."""
    held = [(False, "bill"), (False, "Bills"), (False, "receipt"), (True, "managed")]
    held += [(False, "manages")]
    manages = Candidate("relation_verb", "manages", "change", ("manages",))
    hits = ontology_reach.shadow_hits([INVOICE, manages], held)
    assert hits.spellings == {"bill", "Bills", "managed", "manages"}
    assert hits.own == {
        ("bill", "entity_type", "invoice"),
        ("Bills", "entity_type", "invoice"),
        ("managed", "relation_verb", "manages"),
    }
    retire = Candidate("entity_type", "invoice", "retire", ("invoice", "bill"))
    vendor = Candidate("entity_type", "vendor", "add", ("vendor", "bill"))
    assert ontology_reach.shadow_hits([retire, vendor], held).own == set()


def test_the_rows_the_shadows_read_leaves_out_change_no_reach() -> None:
    """Fails when a row `ShadowHits.own` leaves out would have shadowed a candidate:
    billing copies invoice, ops copies it under the alias `receipt` the org's receipt is
    named, and support's own verb `managed` takes the org verb's stored form."""
    receipt = Candidate("entity_type", "receipt", "change", ("receipt",))
    manages = Candidate("relation_verb", "manages", "change", ("manages",))
    candidates = [INVOICE, receipt, manages]
    rows = [
        _held("billing", "invoice", name="invoice"),
        _held("billing", "bill", name="invoice"),
        _held("ops", "receipt", name="invoice"),
        _held("ops", "Bills", name="invoice"),
        _held("support", "managed", "relation_verb", name="managed"),
        _held("support", "manages", "relation_verb", name="manages"),
    ]
    hits = ontology_reach.shadow_hits(candidates, {(h.verb, h.spelling) for h in rows})
    kept = [h for h in rows if (h.spelling, h.kind, h.name) not in hits.own]
    assert len(kept) == 2
    whole = ontology_reach.reach(candidates, [], NAMESPACES, shadows=rows)
    assert ontology_reach.reach(candidates, [], NAMESPACES, shadows=kept) == whole
    assert whole.shadowed == (
        Shadowed("ops", "receipt", name=True),
        Shadowed("support", "managed", name=True),
    )


def test_a_tracker_counts_for_a_relation_verb_and_never_for_a_type() -> None:
    """Fails when a tracker namespace, which reads relation verbs alone, is counted among
    those an entity type is delivered to, offered in, shadowed in or is the first type of,
    or is left out of a relation verb's: support is a tracker."""
    trackers = ("support",)
    add = Candidate("entity_type", "invoice", "add", ("invoice",), usage_notes=True, offered=True)
    verb = Candidate("relation_verb", "bills", "add", ("bills",), usage_notes=True, offered=True)
    held = [_held("support", "invoice"), _held("support", "bills")]
    reached = ontology_reach.reach(
        [add, verb],
        [],
        NAMESPACES,
        trackers=trackers,
        shadows=held,
        org_types_before=0,
        org_types_after=1,
    )
    typed = reached.per_term[("entity_type", "invoice")]
    assert (typed.namespaces, typed.delivered_in, typed.offered_in, typed.shadowed) == (
        3,
        3,
        3,
        (),
    )
    verbs = reached.per_term[("relation_verb", "bills")]
    assert (verbs.namespaces, verbs.delivered_in, verbs.offered_in) == (4, 4, 4)
    assert verbs.shadowed == (Shadowed("support", "bills", name=True),)
    # billing, payments and ops get their first type; the confirm counts the verb's reach
    assert (reached.first_type_in, reached.namespaces) == (3, 4)
    alone = ontology_reach.reach([add], [], NAMESPACES, trackers=trackers)
    assert alone.namespaces == 3


def test_the_first_org_type_and_the_offer_passed_are_counted_per_namespace() -> None:
    """Fails when a namespace with types of its own is said to get its first, or when one
    already past the offer is counted again."""
    per_namespace = [
        {"namespace": "billing", "own_types": 0, "hidden_types": 0, "loses_parent": []},
        {
            "namespace": "payments",
            "own_types": OFFERED_ONTOLOGY_NAMES,
            "hidden_types": 0,
            "loses_parent": [("payment", "refund")],
        },
    ]
    add = Candidate("entity_type", "invoice", "add", ("invoice",))
    reached = ontology_reach.reach(
        [add],
        _terms(),
        NAMESPACES,
        per_namespace=per_namespace,
        org_types_before=0,
        org_types_after=1,
    )
    # billing, support and ops hold no type of their own
    assert (reached.first_type_in, reached.over_offer_in) == (3, 1)
    assert reached.loses_parent == (LostParent("payments", "payment", ("refund",)),)


def test_each_sentence_is_said_only_for_a_nonzero_part() -> None:
    assert ontology_reach_text.lines(Reach(namespaces=4)) == ["No namespace copies or hides it."]
    reach = Reach(
        namespaces=6,
        copied=Sample(5, ("a", "b", "c", "d")),
        shadowed=(Shadowed("ops", "bill"), Shadowed("support", "invoices", name=True)),
        loses_parent=(LostParent("payments", "payment", ("refund", "chargeback")),),
        delivered_in=1,
        offered_in=2,
        first_type_in=1,
        over_offer_in=1,
        shadow_checked=False,
    )
    lines = ontology_reach_text.lines(reach)
    assert lines[:5] == [
        "Copied in a, b, c and 2 more.",
        "Alias bill shadowed in ops.",
        "Name invoices shadowed in support.",
        "In payments, refund and chargeback lose their parent type payment.",
        "Delivered to agents in 1 namespace (has usage notes).",
    ]
    one = Reach(loses_parent=(LostParent("ops", "service", ("api",)),))
    assert "In ops, api loses its parent type service." in ontology_reach_text.lines(one)
    assert "Extraction offers it in 2 namespaces." in lines
    assert lines[-2].startswith(f"1 namespace passes {OFFERED_ONTOLOGY_NAMES} accepted types")
    assert lines[-1].startswith("Shadowing not checked")


def test_a_use_says_where_memory_facts_follow_it() -> None:
    reach = Reach(namespaces=4, memory_facts_in=3, memory_facts_own=Sample(1, ("ops",)))
    lines = ontology_reach_text.lines(reach, use=True)
    assert lines[-1] == "Memory facts follow this in 3 namespaces; ops keeps its own setting."


def test_a_namespace_spelling_of_the_terms_name_is_said_a_name() -> None:
    """Fails when a namespace spelling that folds as the changed term's name is told as an
    alias it shadows: the term then applies nowhere in that namespace."""
    reached = ontology_reach.reach(
        [INVOICE],
        _terms(),
        NAMESPACES,
        shadows=[_held("ops", "Invoices"), _held("ops", "bill")],
    )
    assert reached.shadowed == (
        Shadowed("ops", "Invoices", name=True),
        Shadowed("ops", "bill"),
    )


def test_a_seed_relations_copies_keep_its_text_and_its_memory_facts_use() -> None:
    """Fails when a copy of a seed relation, which replaces relation fields only, is left
    out of the namespaces told its usage notes or offered it, when a copy that follows the
    org's memory-facts use is left out of those the use reaches, or when a pinned copy is
    taken off twice: payments copies and follows, billing copies and chose its own use, ops
    hides it, support holds no row."""
    use = Candidate("relation_verb", "blocks", "use", ("blocks",), usage_notes=True, offered=True)
    rows = _terms(
        "relation_verb",
        "blocks",
        copied=("billing", "payments"),
        pinned=("billing",),
        hidden=("ops",),
    )
    reached = ontology_reach.reach([use], rows, NAMESPACES)
    assert (reached.memory_facts_in, reached.memory_facts_own) == (2, Sample(1, ("billing",)))
    # the org's text reaches every copy; the offer only where memory facts take the use
    assert (reached.delivered_in, reached.offered_in) == (3, 2)
    stop = Candidate("relation_verb", "blocks", "stop", ("blocks",), offered=False)
    stopped = ontology_reach.reach([stop], rows, NAMESPACES)
    assert (stopped.memory_facts_in, stopped.offered_in) == (2, 0)
    # an org verb's copies keep their own row, as an entity type's do
    verb = Candidate("relation_verb", "manages", "change", ("manages",), offered=True)
    rows = _terms("relation_verb", "manages", copied=("billing",), hidden=("ops",))
    assert ontology_reach.reach([verb], rows, NAMESPACES).offered_in == 2


def test_extraction_offers_a_type_a_memory_verb_and_a_used_seed_relation() -> None:
    assert ontology_reach.offers("entity_type", "invoice", {}, None)
    assert ontology_reach.offers("relation_verb", "manages", {}, None)
    # a derived rule computes links at read, and a seed relation is offered while used
    assert not ontology_reach.offers("relation_verb", "reports_to", {"derived": {"path": []}}, None)
    assert not ontology_reach.offers("relation_verb", "blocks", {}, None)
    assert ontology_reach.offers("relation_verb", "blocks", {}, True)
    assert not ontology_reach.offers("attribute", "tier", {}, None)
