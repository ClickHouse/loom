"""How a write drawn from per-item reads is settled (`labels.decide`): every row of its
table, first that holds, and that the readers are read only on the readers' row
(`needs_readers`)."""

from __future__ import annotations

import pytest

from server.core.label_scope import ItemRef
from server.memory.domain.labels import NOT_ATTRIBUTED, Outcome, Rule, decide, needs_readers

P = "p1@example.com"


def _items(n: int) -> tuple[ItemRef, ...]:
    return tuple(ItemRef("acl-" + "ab" * 12, f"https://docs.example.com/{i}") for i in range(n))


def _rule(
    requested: Outcome = "auto",
    *,
    person_writes: bool = False,
    revising_kept: bool = False,
    max_items: int = 4,
    kept_max: int = 8,
) -> Rule:
    return Rule(requested, person_writes, revising_kept, max_items, kept_max)


@pytest.mark.parametrize(
    ("n", "person", "rule", "admitted", "outcome", "reason", "applied"),
    [
        # past the kept limit, whatever is asked
        (9, P, _rule("labelled"), None, "refused", None, ""),
        (9, "", _rule(), None, "refused", None, ""),
        # kept asked, with a person
        (2, P, _rule("kept"), None, "kept", "derived_from_mirror", ""),
        (6, P, _rule("kept"), None, "kept", "derived_from_mirror", ""),
        # past the width: kept, or withheld for a writer with no person
        (5, P, _rule("labelled"), None, "kept", "per_item_label_too_wide", ""),
        (5, "", _rule(), None, "withheld", "per_item_label_too_wide", ""),
        (5, "", _rule("kept"), None, "withheld", "per_item_label_too_wide", ""),
        # no person: labelled, a kept request served otherwise
        (2, "", _rule(), None, "labelled", "derived_from_mirror", ""),
        (2, "", _rule("kept"), None, "labelled", "derived_from_mirror", "no_person"),
        # a revision of the person's own kept row
        (2, P, _rule(revising_kept=True), None, "kept", "derived_from_mirror", ""),
        (2, P, _rule("labelled", revising_kept=True), None, "labelled", "derived_from_mirror", ""),
        # labelled asked, or the target labels people's writes
        (2, P, _rule("labelled"), None, "labelled", "derived_from_mirror", ""),
        (2, P, _rule(person_writes=True), None, "labelled", "derived_from_mirror", ""),
        # the readers' row
        (2, P, _rule(), True, "labelled", "derived_from_mirror", ""),
        (2, P, _rule(), False, "kept", "derived_from_mirror", ""),
        (2, P, _rule(), None, "kept", "derived_from_mirror", ""),
    ],
)
def test_each_row_of_the_table(
    n: int,
    person: str,
    rule: Rule,
    admitted: bool | None,
    outcome: str,
    reason: str | None,
    applied: str,
) -> None:
    got = decide(_items(n), person, rule, readers_admitted=admitted)
    assert (got.outcome, got.reason, got.applied) == (outcome, reason, applied)
    assert got.items == _items(n) and got.person == person


@pytest.mark.parametrize(
    ("n", "person", "rule", "reads"),
    [
        (9, P, _rule(), False),
        (2, P, _rule("kept"), False),
        (5, P, _rule(), False),
        (2, "", _rule(), False),
        (2, P, _rule(revising_kept=True), False),
        (2, P, _rule("labelled"), False),
        (2, P, _rule(person_writes=True), False),
        (2, P, _rule(), True),
    ],
)
def test_only_the_readers_row_reads_the_readers(
    n: int, person: str, rule: Rule, reads: bool
) -> None:
    assert needs_readers(_items(n), person, rule) is reads


def test_a_readers_row_outcome_says_so() -> None:
    assert decide(_items(2), P, _rule(), readers_admitted=True).by_readers
    assert not decide(_items(2), P, _rule("labelled"), readers_admitted=None).by_readers


def test_a_write_with_no_item_is_not_attributed() -> None:
    assert decide((), P, _rule("kept"), readers_admitted=None) is NOT_ATTRIBUTED
