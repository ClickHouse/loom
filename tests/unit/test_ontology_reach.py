"""Where an org change reaches (`ontology_reach`) and its sentences
(`ontology_reach_text`): the namespaces that copy or hide a term, which the change leaves
alone, the spellings a namespace term shadows, the first entity type and the extraction
offer passed, and each sentence said only when its count is nonzero."""

from __future__ import annotations

from server.identity.domain import ontology_reach, ontology_reach_text
from server.identity.domain.ontology_offer import OFFERED_ONTOLOGY_NAMES
from server.identity.domain.ontology_reach import Candidate, Reach, Sample

NAMESPACES = ("billing", "payments", "support", "ops")
INVOICE = Candidate("entity_type", "invoice", "change", ("invoice", "bill"), usage_notes=True)


def _terms(**counts: tuple[str, ...]) -> list[dict[str, object]]:
    row: dict[str, object] = {"kind": "entity_type", "name": "invoice"}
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
    assert hits == {"Bills"}
    reached = ontology_reach.reach([INVOICE], _terms(), NAMESPACES, shadows=[("ops", "BILL")])
    assert reached.shadowed == (("ops", "BILL"),)


def test_the_first_org_type_and_the_offer_passed_are_counted_per_namespace() -> None:
    """Fails when a namespace with types of its own is said to get its first, or when one
    already past the offer is counted again."""
    per_namespace = [
        {"namespace": "billing", "own_types": 0, "hidden_types": 0, "loses_parent": []},
        {
            "namespace": "payments",
            "own_types": OFFERED_ONTOLOGY_NAMES,
            "hidden_types": 0,
            "loses_parent": ["refund"],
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
    assert reached.loses_parent == (("payments", ("refund",)),)


def test_each_sentence_is_said_only_for_a_nonzero_part() -> None:
    assert ontology_reach_text.lines(Reach(namespaces=4)) == ["No namespace copies or hides it."]
    reach = Reach(
        namespaces=6,
        copied=Sample(5, ("a", "b", "c", "d")),
        shadowed=(("ops", "bill"),),
        loses_parent=(("payments", ("refund",)),),
        delivered_in=1,
        offered_in=2,
        first_type_in=1,
        over_offer_in=1,
        shadow_checked=False,
    )
    lines = ontology_reach_text.lines(reach)
    assert lines[:4] == [
        "Copied in a, b, c and 2 more.",
        "Alias bill shadowed in ops.",
        "In payments, refund loses its parent type.",
        "Delivered to agents in 1 namespace (has usage notes).",
    ]
    assert "Extraction offers it in 2 namespaces." in lines
    assert lines[-2].startswith(f"1 namespace passes {OFFERED_ONTOLOGY_NAMES} accepted types")
    assert lines[-1].startswith("Shadowing not checked")


def test_a_use_says_where_memory_facts_follow_it() -> None:
    reach = Reach(namespaces=4, memory_facts_in=3, memory_facts_own=Sample(1, ("ops",)))
    lines = ontology_reach_text.lines(reach, use=True)
    assert lines[-1] == "Memory facts follow this in 3 namespaces; ops keeps its own setting."
