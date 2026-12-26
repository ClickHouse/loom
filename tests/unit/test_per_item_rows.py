"""Which of a person erasure's derived rows are per-item (`per_item_rows`): a row stored in
a mirror, or one whose label carries items or whose sources hold the person's copies
behind a mirror line, admitted only when the check admits every one of its items and
never for a mirror's own item, counted once on the first mirror line in code order that
holds one of its items, and on none when no line in reach does.

A defect these fail on: a row with namespace labels only, or none, taken as per-item; a
mirror's row or a set holding the retired marker admitted; a row admitted on some of its
items; a row with items behind two lines counted twice; or a row behind no line counted
on one."""

from __future__ import annotations

from server.core.label_scope import RETIRED_ITEM, ItemRef
from server.erasure.domain import per_item_rows as pr

MIRROR = "acl-0123456789abcdef01234567"
OTHER = "acl-fedcba9876543210fedcba98"
A = ItemRef(MIRROR, "drive://acme/a")
B = ItemRef(OTHER, "drive://acme/b")


def test_a_mirror_row_and_a_row_whose_label_carries_items_are_per_item() -> None:
    assert pr.is_per_item(MIRROR, ())
    assert pr.is_per_item(f"{MIRROR}~derived", ())
    assert pr.is_per_item("eng~derived", (A,))
    # Namespace labels only, and no label at all.
    assert not pr.is_per_item("eng~derived", ())
    assert not pr.is_per_item("eng", ())


def test_a_rows_copies_are_its_sources_behind_a_mirror_line() -> None:
    """As found, (namespace, address) tuples; as recorded, JSON lists."""
    assert pr.copies({("eng", "zoom://acme/planning"), (MIRROR, A.source_uri)}) == (A,)
    assert pr.copies([["eng", "zoom://acme/planning"], [OTHER, B.source_uri]]) == (B,)
    assert pr.copies(()) == ()


def test_a_mirror_rows_only_item_is_its_mirror_with_no_address() -> None:
    assert pr.row_items(MIRROR, (A, B)) == (ItemRef(MIRROR, ""),)
    assert pr.row_items("eng~derived", (B, A, B)) == (A, B)


def test_a_row_is_admitted_only_when_the_check_admits_every_item() -> None:
    assert pr.admitted((A, B), {A, B})
    assert not pr.admitted((A, B), {A})
    assert not pr.admitted((), {A})
    # Neither a mirror's own item nor the retired marker is ever admitted.
    assert not pr.admitted((ItemRef(MIRROR, ""),), {ItemRef(MIRROR, "")})
    assert not pr.admitted((A, RETIRED_ITEM), {A, RETIRED_ITEM})


def test_a_row_counts_on_the_first_line_in_code_order_that_holds_an_item() -> None:
    codes = sorted({OTHER, MIRROR})
    assert pr.line_of((B, A), codes) == MIRROR
    assert pr.line_of((B,), codes) == OTHER
    assert pr.line_of((ItemRef(MIRROR, ""),), [MIRROR]) == MIRROR


def test_a_row_whose_items_sit_behind_no_line_in_reach_counts_on_none() -> None:
    assert pr.line_of((A,), [OTHER]) == ""
    assert pr.line_of((A,), ()) == ""
    assert pr.line_of((), [MIRROR]) == ""


def test_the_check_is_sent_each_checkable_item_once() -> None:
    rows = [(B, A), (A,), (ItemRef(MIRROR, ""),), (RETIRED_ITEM,)]
    assert pr.distinct_items(rows) == [A, B]
