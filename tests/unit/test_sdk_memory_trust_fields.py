"""The Python SDK keeps a decision's trust fields when the server sends them."""

from loom.memory import _parse_search_hit

from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit
from server.memory.domain.review_state import Confirmation


def _wire(**trust: object) -> dict:
    hit = _MemorySearchHit(
        memory_key="ship_day",
        memory_type="decision" if trust else "semantic",
        content_excerpt="Ship on Tuesday.",
        distance=0.2,
        similarity=0.8,
        **trust,
    )
    return MemorySearchOutput(results=[hit], embedding_model="test").model_dump(mode="json")[
        "results"
    ][0]


def test_an_unconfirmed_meeting_hit_reads_as_one() -> None:
    hit = _parse_search_hit(
        _wire(origin="meeting", confirmation=Confirmation(state="unconfirmed"), check_flags=[])
    )
    assert hit.origin == "meeting"
    assert hit.confirmation is not None and hit.confirmation["state"] == "unconfirmed"
    assert hit.check_flags == []


def test_a_decision_keeps_its_people_due_date_and_the_basis_for_each() -> None:
    hit = _parse_search_hit(
        _wire(
            decision_maker="lead",
            decision_maker_basis="reviewed",
            owner="maintainer",
            owner_basis="stated",
            due="2026-01-06",
            due_basis="field",
        )
    )
    assert (hit.decision_maker, hit.decision_maker_basis) == ("lead", "reviewed")
    assert (hit.owner, hit.owner_basis) == ("maintainer", "stated")
    assert (hit.due, hit.due_basis) == ("2026-01-06", "field")


def test_a_row_that_is_no_decision_carries_no_trust_fields() -> None:
    hit = _parse_search_hit(_wire())
    assert (hit.origin, hit.confirmation, hit.check_flags) == (None, None, None)
    assert (hit.decision_maker, hit.decision_maker_basis) == (None, None)
    assert (hit.owner, hit.owner_basis) == (None, None)
    assert (hit.due, hit.due_basis) == (None, None)
