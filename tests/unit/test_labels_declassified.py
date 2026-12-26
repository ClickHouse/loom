"""`labels.declassified`: a drop removes the current incarnation's label entry and the
removal entries it holds, and never a person's entry or an earlier incarnation's."""

from __future__ import annotations

from server.core import set_ids
from server.memory.domain.labels import declassified


def test_dropping_one_of_two_leaves_the_other() -> None:
    assert declassified(["legal#0", "sales#0"], [], {"legal#0"}) == (("sales#0",), ())


def test_dropping_the_last_entry_empties_the_label() -> None:
    entries, removed = declassified(["legal#0"], [], {"legal#0"})
    assert (entries, removed) == ((), ())
    assert set_ids.set_id(entries) == 0


def test_the_removals_of_a_dropped_namespace_go() -> None:
    out = declassified(
        ["sales#0"],
        ["legal#0:everyone", "legal#0:public", "hr#2:default_label"],
        {"legal#0"},
    )
    assert out == (("sales#0",), ("hr#2:default_label",))


def test_a_person_entry_stays() -> None:
    assert declassified(["legal#0", "user:ana"], [], {"legal#0", "user:ana"}) == (
        ("user:ana",),
        (),
    )


def test_an_earlier_incarnation_stays() -> None:
    out = declassified(["legal#1", "legal#2"], ["legal#1:public"], {"legal#2"})
    assert out == (("legal#1",), ("legal#1:public",))
