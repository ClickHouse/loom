"""A card example's answer judged: the hits each read an example may call holds, whether
they show its expected property, the card's place among a routing read's catalogue hits
and the share of examples that rank it first."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.domain.catalog_card import ExpectedProperty, card_uri
from server.knowledge.domain.example_questions import card_rank, check_property, hit_at_1, hits_of

NS, SOURCE = "support", "tickets"
TAG = "source:tickets"


def _hit(*tags: str, **text: str) -> dict[str, Any]:
    return {"tags": list(tags), **text}


# ---- the hits of each read


@pytest.mark.parametrize(
    ("op", "answer", "count"),
    [
        ("knowledge.search", {"results": [_hit(TAG), _hit()]}, 2),
        ("search.query", {"knowledge": {"results": [_hit(TAG)]}, "memory": {"results": [{}]}}, 1),
        ("knowledge.get", {"found": True, "tags": [TAG], "content": "the page"}, 1),
        ("knowledge.get", {"found": False}, 0),
        ("knowledge.list", {"rows": [_hit(TAG), _hit(TAG), _hit()]}, 3),
        ("knowledge.search", {}, 0),
        ("search.query", {"knowledge": {}}, 0),
        ("knowledge.list", {"rows": None}, 0),
    ],
)
def test_each_read_holds_its_own_hits(op: str, answer: dict[str, Any], count: int) -> None:
    """Fails when a search's memory section counts as the source's documents, a get that
    found nothing counts as a hit, or a missing key raises."""
    assert len(hits_of(op, answer)) == count


def test_a_get_that_found_its_document_is_its_one_hit() -> None:
    answer = {"found": True, "tags": [TAG], "title": "Refunds"}
    assert hits_of("knowledge.get", answer) == [answer]


# ---- the expected property


def test_no_hit_misses_min_hits() -> None:
    assert check_property([], ExpectedProperty(), TAG) == "min_hits"


def test_enough_hits_from_another_source_miss_from_source() -> None:
    """Fails when hits of another source count, or their miss reads as too few hits."""
    others = [_hit("source:wiki")] * 3
    assert check_property(others, ExpectedProperty(min_hits=2), TAG) == "from_source"
    assert check_property(others[:1], ExpectedProperty(min_hits=2), TAG) == "min_hits"


def test_from_source_false_counts_every_hit() -> None:
    others = [_hit("source:wiki")] * 2
    assert check_property(others, ExpectedProperty(min_hits=2, from_source=False), TAG) == ""


def test_contains_is_matched_in_any_case_over_the_counted_hits() -> None:
    """Fails when the text is compared in its case, read from a hit of another source, or
    missed in the title or the preview."""
    hits = [_hit(TAG, content="Refund POLICY for annual plans"), _hit("source:wiki", content="x")]
    assert check_property(hits, ExpectedProperty(contains="refund policy"), TAG) == ""
    assert check_property(hits, ExpectedProperty(contains="zzqx"), TAG) == "contains"
    wiki = [_hit(TAG), _hit("source:wiki", content="zzqx")]
    assert check_property(wiki, ExpectedProperty(contains="zzqx"), TAG) == "contains"
    titled = [_hit(TAG, title="Escalation"), _hit(TAG, content_preview="On-call rota")]
    assert check_property(titled, ExpectedProperty(min_hits=2, contains="ROTA"), TAG) == ""


def test_the_default_property_asks_one_hit_from_the_source() -> None:
    assert check_property([_hit(TAG)], ExpectedProperty(), TAG) == ""


# ---- the card's place among the catalogue hits


def _card(namespace: str, name: str, kind: str = "source", source: str | None = None) -> Any:
    uri = card_uri(namespace, source or name)
    return {"type": kind, "name": name, "namespace": namespace, "source_uri": uri}


def test_the_card_ranks_where_its_first_hit_stands() -> None:
    """Fails when the place is 0-based, or a hit past the card's is taken."""
    ours = _card(NS, SOURCE)
    assert card_rank([ours, _card(NS, "wiki")], NS, SOURCE) == 1
    assert card_rank([_card(NS, "wiki"), _card(NS, "faq"), ours, ours], NS, SOURCE) == 3
    assert card_rank([_card(NS, "wiki")], NS, SOURCE) == 0
    assert card_rank([], NS, SOURCE) == 0


def test_an_item_of_the_source_reads_its_card() -> None:
    """An item's hit is named after the item and addressed at its source's card."""
    item = _card(NS, "Escalations", kind="item", source=SOURCE)
    assert card_rank([_card(NS, "wiki"), item], NS, SOURCE) == 2


def test_a_card_of_the_same_name_elsewhere_or_of_another_type_is_not_the_cards() -> None:
    """Fails when a namespace's card of the name, or a repository set's, counts."""
    elsewhere = _card("billing", SOURCE)
    repository = _card(NS, SOURCE, kind="repository_set")
    assert card_rank([elsewhere, repository], NS, SOURCE) == 0


# ---- Hit@1


def test_hit_at_1_is_the_share_of_ranked_examples_ranked_first() -> None:
    assert hit_at_1([1, 2, None, 1]) == 0.667
    assert hit_at_1([0, 1]) == 0.5
    assert hit_at_1([None, None]) is None
    assert hit_at_1([]) is None
