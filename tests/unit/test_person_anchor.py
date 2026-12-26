"""`person_identity.anchor`: an identity's address is the candidate record first seen
earliest, ties broken by address, and the kept end of a `same` decision stands for its
other end."""

from __future__ import annotations

from datetime import datetime, timedelta

from server.memory.domain.person_identity import Holder, anchor

T0 = datetime(2026, 1, 5, 9, 0)


def _holder(key: str, days: int, *, namespace: str = "people") -> Holder:
    return Holder(
        address=f"entity:person/{key}",
        namespace=namespace,
        kind="person",
        origin=f"stream:{key}",
        first_seen=T0 + timedelta(days=days),
        person_keys=("k1",),
    )


def test_the_record_first_seen_earliest_is_the_anchor() -> None:
    old, new = _holder("zed", 0), _holder("ada", 3)
    assert anchor([new, old], {}) == old


def test_a_tie_on_first_seen_breaks_by_address() -> None:
    ada, bob = _holder("ada", 1), _holder("bob", 1, namespace="hr")
    assert anchor([bob, ada], {}) == ada


def test_a_same_decision_s_kept_end_stands_for_its_other_end() -> None:
    old, kept = _holder("ada", 0), _holder("bob", 2)
    assert anchor([old, kept], {old.address: kept.address}) == kept


def test_a_kept_end_that_is_no_candidate_leaves_its_other_end() -> None:
    old, new = _holder("ada", 0), _holder("bob", 2)
    assert anchor([old, new], {old.address: "entity:person/cy"}) == old


def test_decisions_that_leave_no_candidate_leave_every_one() -> None:
    ada, bob = _holder("ada", 0), _holder("bob", 2)
    kept = {ada.address: bob.address, bob.address: ada.address}
    assert anchor([bob, ada], kept) == ada


def test_no_candidate_is_no_anchor() -> None:
    assert anchor([], {}) is None
