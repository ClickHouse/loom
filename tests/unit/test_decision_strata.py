"""The decision strata's pure instrument: spans, the free gold checks, the quote-position
matcher, the figures with their Wilson intervals, the gate and the person rule."""

from __future__ import annotations

import re
from datetime import date
from typing import get_args

import pytest

from server.core.decision_origins import STRATUM_ORIGINS
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain.decision_strata import (
    Figure,
    GoldDecision,
    Item,
    MinedDecision,
    Pointer,
    Span,
)
from server.tracker.domain.test_signal import wilson_interval


def _figs(figures: dict[str, dict[str, Figure]], origin: str) -> dict[str, tuple[int, int]]:
    return {key: (f.hits, f.n) for key, f in figures[origin].items()}


def test_the_origin_type_lists_the_stratum_origins_in_their_order() -> None:
    assert get_args(ds.Origin) == STRATUM_ORIGINS
    assert ds.FIGURE_KEYS == tuple(ds.GATE)
    assert set(ds.PRECISION_KEYS) < set(ds.GATE)


def test_spans_overlap_in_one_turn_by_characters_or_as_a_whole_turn() -> None:
    assert Span(2, 0, 10).overlaps(Span(2, 9, 20))
    assert not Span(2, 0, 10).overlaps(Span(2, 10, 20))  # [start, end): touching is apart
    assert not Span(2, 0, 10).overlaps(Span(3, 0, 10))  # another turn
    assert Span(2).overlaps(Span(2, 30, 40)) and Span(2, 30, 40).overlaps(Span(2))
    assert not Span(2).overlaps(Span(1))
    assert Span(0, 5, 15).overlaps(Span(0, 0, 6))
    assert not Span(0, 5, 15).overlaps(Span(0, 15, 30))
    assert Span(2).whole_turn and not Span(0, 0, 4).whole_turn


# --- matching and figures ---------------------------------------------------------------------

A = Item("a", "meeting", "set-1", "s", (40, 40, 40), True)
C = Item("c", "document", "", "s", (100,), False)
ITEMS = {"a": A, "c": C}
GOLD = [
    GoldDecision(
        "ga", "a", (Span(1, 0, 20),), maker=Span(1), owner=Span(1, 25, 30), due=date(2026, 3, 10)
    ),
    GoldDecision("gb", "a", (Span(2, 0, 20),), owner=Span(2, 0, 5)),
    GoldDecision("gc", "c", (Span(0, 10, 30),), maker=Span(0, 0, 4)),
]
MINED = [
    MinedDecision(
        "m1",
        "meeting",
        (("a", Span(1, 5, 15)),),
        maker="Priya",
        owner="Marco",
        due=date(2026, 3, 10),
    ),
    MinedDecision("m2", "meeting", (("a", Span(1, 0, 10)),)),
    MinedDecision("m3", "document", (("c", Span(0, 50, 60)),)),
    MinedDecision("m4", "document", (("c", Span(0, 12, 20)),), maker="Lena"),
]
NAMED = {
    ("a", Span(1)): "Priya",
    ("a", Span(1, 25, 30)): "Marco",
    ("a", Span(2, 0, 5)): "Tomas",
    ("c", Span(0, 0, 4)): "Ines",
}


def _person(item: str, span: Span) -> str:
    return NAMED[(item, span)]


def test_match_pairs_one_to_one_and_names_the_split_the_unmatched_and_the_missed() -> None:
    m = ds.match(ITEMS, GOLD, MINED, unchecked=())
    assert m.pairs == (("m1", "ga"), ("m4", "gc"))
    assert m.split == ("m2",)  # a second mined decision on ga in its scope
    assert m.unmatched == ("m3",)  # its quote overlaps no support
    assert m.missed == ("gb",)


def test_match_prefers_the_most_overlapping_quotes_then_the_lowest_ref_then_the_mined_id() -> None:
    gold = [GoldDecision("g2", "c", (Span(0, 0, 10),)), GoldDecision("g1", "c", (Span(0, 50, 60),))]
    one_quote = MinedDecision("a1", "document", (("c", Span(0, 0, 5)),))
    two_quotes = MinedDecision("z9", "document", (("c", Span(0, 1, 2)), ("c", Span(0, 3, 4))))
    assert ds.match({"c": C}, gold, [one_quote, two_quotes], unchecked=()).pairs == (("z9", "g2"),)
    both = MinedDecision("m", "document", (("c", Span(0, 0, 5)), ("c", Span(0, 50, 55))))
    assert ds.match({"c": C}, gold, [both], unchecked=()).pairs == (("m", "g1"),)


def test_a_mined_decision_whose_best_candidate_is_taken_is_a_split_not_a_lesser_pair() -> None:
    gold = [GoldDecision("ga", "a", (Span(1, 0, 20),)), GoldDecision("gb", "a", (Span(1, 20, 40),))]
    first = MinedDecision("m1", "meeting", (("a", Span(1, 2, 10)),))
    # Its quote also reaches gb, but its best candidate is ga, the lower ref of a tie.
    second = MinedDecision("m2", "meeting", (("a", Span(1, 15, 25)),))
    m = ds.match({"a": A}, gold, [first, second], unchecked=())
    assert (m.pairs, m.split, m.missed) == ((("m1", "ga"),), ("m2",), ("gb",))
    figs = ds.figures({"a": A}, gold, [first, second], m, person=_person, unchecked=())
    assert _figs(figs, "meeting")["decision_precision"] == (1, 2)
    assert _figs(figs, "meeting")["decision_recall"] == (1, 2)


def _linked(scope_x: str, scope_y: str) -> tuple[dict[str, Item], list[GoldDecision]]:
    x = Item("x", "meeting", "set-1", scope_x, (30,), True)
    y = Item("y", "chat", "set-1", scope_y, (30,), True)
    gold = [
        GoldDecision("gx", "x", (Span(1, 0, 10),), same_as=(Pointer("y", Span(1, 0, 10)),)),
        GoldDecision("gy", "y", (Span(1, 0, 10),), same_as=(Pointer("x", Span(1, 0, 10)),)),
    ]
    return {"x": x, "y": y}, gold


def test_one_decision_stated_in_two_scopes_takes_a_mined_decision_in_each() -> None:
    mined = [
        MinedDecision("m1", "meeting", (("x", Span(1, 2, 4)),)),
        MinedDecision("m2", "chat", (("y", Span(1, 2, 4)),)),
    ]
    items, gold = _linked("s1", "s2")
    apart = ds.match(items, gold, mined, unchecked=())
    assert apart.pairs == (("m1", "gx"), ("m2", "gy")) and apart.split == ()
    items, gold = _linked("s1", "s1")
    together = ds.match(
        items, gold, mined, unchecked=()
    )  # one scope: the miner should have joined them
    assert together.pairs == (("m1", "gx"),)
    assert together.split == ("m2",)
    assert together.missed == ("gy",)


def test_a_mined_decision_joining_a_group_pairs_with_each_gold_decision_it_quotes() -> None:
    items, gold = _linked("s1", "s1")
    joined = MinedDecision("m", "meeting", (("x", Span(1, 2, 4)), ("y", Span(1, 0, 3))))
    m = ds.match(items, gold, [joined], unchecked=())
    assert m.pairs == (("m", "gx"), ("m", "gy")) and m.missed == ()


def test_figures_count_each_key_per_origin_with_its_wilson_interval() -> None:
    m = ds.match(ITEMS, GOLD, MINED, unchecked=())
    figs = ds.figures(ITEMS, GOLD, MINED, m, person=_person, unchecked=())
    assert set(figs) == set(STRATUM_ORIGINS)
    assert _figs(figs, "meeting") == {
        "decision_precision": (1, 2),
        "decision_recall": (1, 2),
        "maker_precision": (1, 1),
        "owner_precision": (1, 1),
        "owner_recall": (1, 1),  # gb names an owner but nothing paired with it
        "due_precision": (1, 1),
        "lineage_precision": (0, 0),
        "lineage_recall": (0, 0),
    }
    assert _figs(figs, "document") == {
        "decision_precision": (1, 2),
        "decision_recall": (1, 1),
        "maker_precision": (0, 1),  # Lena against Ines
        "owner_precision": (0, 0),
        "owner_recall": (0, 0),
        "due_precision": (0, 0),
        "lineage_precision": (0, 0),
        "lineage_recall": (0, 0),
    }
    assert all(n == 0 for _, n in _figs(figs, "chat").values())
    for origin in STRATUM_ORIGINS:
        for f in figs[origin].values():
            assert f.ci == wilson_interval(f.hits, f.n)
            assert f.value == (f.hits / f.n if f.n else None)


def test_unchecked_gold_counts_in_no_recall_and_a_decision_quoting_only_it_in_no_precision() -> (
    None
):
    m = ds.match(ITEMS, GOLD, MINED, unchecked={"ga"})
    figs = ds.figures(ITEMS, GOLD, MINED, m, person=_person, unchecked={"ga"})
    meeting = _figs(figs, "meeting")
    # m1 and m2 quote only ga, and gb is still missed.
    assert meeting["decision_precision"] == (0, 0)
    assert meeting["decision_recall"] == (0, 1)
    assert meeting["maker_precision"] == meeting["owner_recall"] == (0, 0)
    # A decision quoting no gold, and one quoting checked gold, read as before.
    assert _figs(figs, "document")["decision_precision"] == (1, 2)


def test_a_mined_decision_pairs_with_checked_gold_before_unchecked_gold_it_quotes_more() -> None:
    gold = [GoldDecision("gc", "a", (Span(2, 0, 20),)), GoldDecision("gu", "a", (Span(1, 0, 20),))]
    # Two quotes on unchecked gu and one on checked gc: gu alone is no evidence either way.
    x = MinedDecision(
        "x", "meeting", (("a", Span(1, 0, 5)), ("a", Span(1, 10, 15)), ("a", Span(2, 0, 5)))
    )
    m = ds.match({"a": A}, gold, [x], unchecked={"gu"})
    assert (m.pairs, m.missed) == ((("x", "gc"),), ("gu",))
    figs = _figs(ds.figures({"a": A}, gold, [x], m, person=_person, unchecked={"gu"}), "meeting")
    assert figs["decision_precision"] == figs["decision_recall"] == (1, 1)
    # Without checked gold to read, the most overlapping candidate wins as before.
    assert ds.match({"a": A}, gold, [x], unchecked=()).pairs == (("x", "gu"),)


def test_an_owner_recalled_needs_the_mined_owner_to_be_the_gold_owner() -> None:
    gold = [GoldDecision("g", "a", (Span(1, 0, 20),), owner=Span(1, 25, 30))]
    for owner, hits in (("marco", 1), ("Lena", 0), ("", 0)):
        mined = [MinedDecision("m", "meeting", (("a", Span(1, 0, 5)),), owner=owner)]
        m = ds.match(ITEMS, gold, mined, unchecked=())
        figs = ds.figures(ITEMS, gold, mined, m, person=_person, unchecked=())
        assert _figs(figs, "meeting")["owner_recall"] == (hits, 1)


# --- the gate ---------------------------------------------------------------------------------


def _figure(key: str, hits: int, n: int) -> Figure:
    return ds.figure(key, hits, n)


def test_gate_compares_the_lower_bound_for_decision_precision_and_the_value_elsewhere() -> None:
    figs = {
        "decision_precision": _figure("decision_precision", 35, 40),  # 0.875, lower bound 0.74
        "decision_recall": _figure("decision_recall", 6, 10),  # exactly the threshold
        "owner_precision": _figure("owner_precision", 0, 0),
        "owner_recall": _figure("owner_recall", 0, 0),
    }
    gated = ds.gate(figs)
    assert gated["decision_precision"].state == "fail"
    assert gated["decision_recall"].state == "pass"
    assert gated["owner_precision"].state == "not_measured"  # the miner named no owner
    assert gated["owner_recall"].state == "fail"  # a recall over no gold fails
    # No decision of the origin was judged: nothing shows the miner works there.
    nothing = ds.gate({"decision_precision": _figure("decision_precision", 0, 0)})
    assert nothing["decision_precision"].state == "fail"
    assert (
        ds.gate({"decision_precision": _figure("decision_precision", 400, 400)})[
            "decision_precision"
        ].state
        == "pass"
    )


def test_gate_reads_too_few_below_its_minimum_before_any_other_rule() -> None:
    figs = {
        "decision_precision": _figure("decision_precision", 10, 10),
        "decision_recall": _figure("decision_recall", 0, 0),
        "owner_precision": _figure("owner_precision", 0, 0),
        "lineage_recall": _figure("lineage_recall", 30, 30),
    }
    gated = ds.gate(figs, min_n=30)
    assert {key: f.state for key, f in gated.items()} == {
        "decision_precision": "too_few",
        "decision_recall": "too_few",
        "owner_precision": "too_few",
        "lineage_recall": "pass",
    }
    assert gated["decision_precision"].hits == 10  # the counts stay


def test_an_origin_passes_when_every_figure_passes_or_was_not_measured() -> None:
    assert ds.passes(ds.gate({"owner_precision": _figure("owner_precision", 0, 0)}))
    assert ds.passes(ds.gate({"decision_recall": _figure("decision_recall", 9, 10)}))
    assert not ds.passes(ds.gate({"decision_recall": _figure("decision_recall", 1, 10)}))
    assert not ds.passes(ds.gate({"lineage_recall": _figure("lineage_recall", 0, 0)}))


# --- lineage ----------------------------------------------------------------------------------

M = Item("m", "meeting", "set-1", "s", (40, 40), True)
CH = Item("ch", "chat", "set-1", "s", (40, 40), True)
IS = Item("is", "issue", "set-1", "s", (40,), True)
LINKED = {"m": M, "ch": CH, "is": IS}
LINKED_GOLD = [
    GoldDecision("gm", "m", (Span(1, 0, 20),)),
    GoldDecision("gch", "ch", (Span(1, 0, 20),), same_as=(Pointer("m", Span(1, 5, 10)),)),
    GoldDecision("gis", "is", (Span(1, 0, 20),), same_as=(Pointer("m", Span(1, 5, 10)),)),
    GoldDecision("gch2", "ch", (Span(2, 0, 20),)),
]


def _lineage(
    mined: list[MinedDecision], unchecked: frozenset[str] = frozenset()
) -> dict[str, tuple[tuple[int, int], tuple[int, int]]]:
    m = ds.match(LINKED, LINKED_GOLD, mined, unchecked=unchecked)
    figs = ds.figures(LINKED, LINKED_GOLD, mined, m, person=_person, unchecked=unchecked)
    return {
        o: (_figs(figs, o)["lineage_precision"], _figs(figs, o)["lineage_recall"])
        for o in ("meeting", "chat", "issue")
    }


def test_a_mined_decision_joining_three_items_counts_each_pair_under_both_origins() -> None:
    joined = MinedDecision(
        "d", "meeting", (("m", Span(1, 0, 4)), ("ch", Span(1, 0, 4)), ("is", Span(1, 0, 4)))
    )
    assert _lineage([joined]) == {o: ((2, 2), (2, 2)) for o in ("meeting", "chat", "issue")}
    assert ds.pairs_by_origin(LINKED, LINKED_GOLD, unchecked=()) == {
        "meeting": 2,
        "chat": 2,
        "issue": 2,
    }


def test_a_wrong_join_fails_its_pair_and_recalls_nothing() -> None:
    wrong = MinedDecision("w", "meeting", (("m", Span(1, 0, 4)), ("ch", Span(2, 0, 4))))
    assert _lineage([wrong]) == {
        "meeting": ((0, 1), (0, 2)),
        "chat": ((0, 1), (0, 2)),
        "issue": ((0, 0), (0, 2)),
    }


def test_unchecked_gold_still_joins_its_group_and_leaves_lineage_gold_to_checked_items() -> None:
    joined = MinedDecision("d", "chat", (("ch", Span(1, 0, 4)), ("is", Span(1, 0, 4))))
    assert _lineage([joined], frozenset({"gm"})) == {
        "meeting": ((0, 0), (0, 0)),
        "chat": ((1, 1), (1, 1)),
        "issue": ((1, 1), (1, 1)),
    }


def test_an_item_whose_quotes_state_only_unchecked_gold_joins_no_lineage_pair() -> None:
    # d links m to ch's first decision: a hit while ch's gold is checked, and with it
    # unchecked no evidence, as the pair is no lineage gold either.
    linked = MinedDecision("d", "meeting", (("m", Span(1, 0, 4)), ("ch", Span(1, 0, 4))))
    assert _lineage([linked])["chat"] == ((1, 1), (1, 2))
    assert _lineage([linked], frozenset({"gch"}))["chat"] == ((0, 0), (0, 0))
    # w joins m to ch's second decision: a miss while that is checked, no evidence when not.
    wrong = MinedDecision("w", "meeting", (("m", Span(1, 0, 4)), ("ch", Span(2, 0, 4))))
    assert _lineage([wrong], frozenset({"gch2"}))["meeting"] == ((0, 0), (0, 2))
    # b also quotes ch's checked second decision: the unchecked first cannot make it a hit.
    both = MinedDecision(
        "b", "meeting", (("m", Span(1, 0, 4)), ("ch", Span(1, 0, 4)), ("ch", Span(2, 0, 4)))
    )
    assert _lineage([both], frozenset({"gch"}))["chat"] == ((0, 1), (0, 0))


def test_gold_pairs_across_scopes_are_not_lineage_gold() -> None:
    items = {**LINKED, "is": Item("is", "issue", "set-1", "other", (40,), True)}
    assert ds.pairs_by_origin(items, LINKED_GOLD, unchecked=()) == {"meeting": 1, "chat": 1}


def test_gold_on_an_item_outside_the_items_given_still_joins_its_group() -> None:
    # The meeting and the document each restate the issue's decision, and the run left the
    # issue out: its gold counts nowhere and still makes the other two one decision.
    issue = Span(1, 0, 20)
    gold = [
        GoldDecision("gi", "i", (issue,)),
        GoldDecision("gm", "m", (Span(1, 0, 20),), same_as=(Pointer("i", issue),)),
        GoldDecision("gd", "d", (Span(0, 0, 20),), same_as=(Pointer("i", issue),)),
    ]
    items = {
        "m": Item("m", "meeting", "set-1", "s", (40,), True),
        "d": Item("d", "document", "set-1", "s", (40,), False),
    }
    both = MinedDecision("x", "meeting", (("m", Span(1, 0, 4)), ("d", Span(0, 0, 4))))
    m = ds.match(items, gold, [both], unchecked=())
    assert (m.pairs, m.split, m.missed) == ((("x", "gd"), ("x", "gm")), (), ())
    figs = ds.figures(items, gold, [both], m, person=_person, unchecked=())
    assert _figs(figs, "meeting")["decision_precision"] == (1, 1)
    for o in ("meeting", "document"):
        assert _figs(figs, o)["decision_recall"] == (1, 1)
        assert _figs(figs, o)["lineage_precision"] == (1, 1)
        assert _figs(figs, o)["lineage_recall"] == (1, 1)
    assert _figs(figs, "issue")["decision_recall"] == (0, 0)
    assert ds.pairs_by_origin(items, gold, unchecked=()) == {"meeting": 1, "document": 1}


def test_origin_problems_count_checked_gold_among_the_items_given() -> None:
    # Unchecked, gm holds no pair but still joins ch and is; without the issue item, the
    # pairs left are those of the items given.
    assert ds.pairs_by_origin(LINKED, LINKED_GOLD, unchecked={"gm"}) == {"chat": 1, "issue": 1}
    items = {"m": M, "ch": CH}
    assert ds.origin_problems(
        items, LINKED_GOLD, origins=("meeting", "chat"), minimum=2, unchecked={"gch2"}
    ) == [
        "origin meeting: 1 gold decisions, fewer than 2",
        "origin meeting: 0 gold decisions naming an owner, fewer than 30",
        "origin meeting: 1 same-decision item pairs, fewer than 30",
        "origin chat: 1 gold decisions, fewer than 2",
        "origin chat: 0 gold decisions naming an owner, fewer than 30",
        "origin chat: 1 same-decision item pairs, fewer than 30",
    ]


# --- people -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("Priya Raman", "priya   raman", True),
        ("O'Neil", "ONeil", True),
        ("ＰＲＩＹＡ", "priya", True),  # NFKC folds the full-width letters
        ("tomas@acme.example", "Tomas", True),
        ("Tomas", "tomas@acme.example", True),
        ("tomas@acme.example", "tomas@other.example", False),  # two addresses, two people
        ("tomas\uff20acme.example", "Tomas", True),  # NFKC reads the full-width at sign as @
        ("dev.", "dev", False),  # the dot is kept
        ("Priya", "Marco", False),
        ("", "", False),
        ("@acme.example", "", False),
    ],
)
def test_same_person_folds_case_punctuation_whitespace_and_an_address_to_a_bare_name(
    a: str, b: str, same: bool
) -> None:
    assert ds.same_person(a, b) is same


# --- gold as JSON -----------------------------------------------------------------------------


def test_gold_round_trips_through_json() -> None:
    g = GoldDecision(
        "g-1",
        "a",
        (Span(1, 0, 5), Span(2)),
        maker=Span(2),
        owner=Span(0, 3, 9),
        due=date(2026, 3, 10),
        same_as=(Pointer("b", Span(1, 4, 8)),),
    )
    obj = ds.gold_to_json(g)
    assert obj == {
        "ref": "g-1",
        "item": "a",
        "support": [{"turn": 1, "start": 0, "end": 5}, {"turn": 2}],
        "maker": {"turn": 2},
        "owner": {"start": 3, "end": 9},
        "due": "2026-03-10",
        "same_as": [{"item": "b", "span": {"turn": 1, "start": 4, "end": 8}}],
    }
    assert ds.gold_from_json(obj) == g
    assert ds.gold_to_json(GoldDecision("g", "a", (Span(1),))) == {
        "ref": "g",
        "item": "a",
        "support": [{"turn": 1}],
    }


@pytest.mark.parametrize(
    ("obj", "message"),
    [
        ({"ref": "g", "item": "a", "suport": []}, "suport: unknown field"),
        ({"ref": "G 1", "item": "a"}, "ref: needs 1 to 40 of a-z, 0-9, _ and -"),
        ({"ref": "g", "item": ""}, "item: needs an item id"),
        (
            {"ref": "g", "item": "a", "support": [{"turn": 1, "start": 5, "end": 5}]},
            "support[0]: needs 0 <= start < end",
        ),
        ({"ref": "g", "item": "a", "support": [{}]}, "support[0]: a whole turn needs a turn"),
        (
            {"ref": "g", "item": "a", "support": [{"turn": True}]},
            "support[0].turn: needs an integer",
        ),
        (
            {"ref": "g", "item": "a", "support": [{"turn": 1, "line": 2}]},
            "support[0].line: unknown field",
        ),
        ({"ref": "g", "item": "a", "due": "March 10"}, "due: needs a date as YYYY-MM-DD"),
        (
            {"ref": "g", "item": "a", "same_as": [{"span": {"turn": 1}}]},
            "same_as[0].item: needs an item id",
        ),
        ({"ref": "g", "item": "a", "support": "turn 1"}, "support: needs a list"),
    ],
)
def test_gold_from_json_names_the_field_and_its_problem(
    obj: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match="^" + re.escape(message)):
        ds.gold_from_json(obj)


# --- the free checks --------------------------------------------------------------------------

CHECKED = {
    "a": Item("a", "meeting", "s1", "", (30, 30), True),
    "b": Item("b", "chat", "s1", "", (20,), True),
    "c": Item("c", "document", "", "", (50,), False),
    "d": Item("d", "issue", "s2", "", (10,), True),
}
BROKEN = [
    GoldDecision("g1", "zz", (Span(1, 0, 5),)),
    GoldDecision("g2", "a", ()),
    GoldDecision("g3", "a", (Span(3, 0, 5),)),
    GoldDecision("g4", "a", (Span(1, 0, 40),)),
    GoldDecision("g5", "c", (Span(0, 0, 60),)),
    GoldDecision("g6", "a", (Span(1, 0, 5),), same_as=(Pointer("c", Span(0, 0, 5)),)),
    GoldDecision("g7", "b", (Span(1, 0, 5),), same_as=(Pointer("a", Span(2, 0, 5)),)),
    GoldDecision("g8", "b", (Span(1, 10, 15),), same_as=(Pointer("a", Span(1)),)),
    GoldDecision("g2", "a", (Span(2, 10, 12),)),
    GoldDecision("g10", "c", (Span(1, 0, 5),)),
    GoldDecision("g11", "a", (Span(0, 0, 5),)),
    GoldDecision("g12", "d", (Span(1, 0, 5),), owner=Span(1, 0, 11)),
]
BROKEN_LINES = [
    "gold g2: support needs 1 to 8 spans",
    "gold g3: turn 3 is past the item's 2 turns",
    "gold g4: characters 0-40 are outside turn 1",
    "gold g6: same_as names item c, which is not another item of set s1",
    "gold g2: duplicate ref",
    "gold g11: turn 0 names no turn of the item's 2 turns",
    "gold g7: same_as points at no gold decision of item a",
    "gold g8: same_as points at more than one gold decision of item a",
    "gold g5: characters 0-60 are outside the item",
    "gold g10: turn 1 is past the item's 0 turns",
    "gold g12: characters 0-11 are outside turn 1",
    "gold g1: item zz is not in the set",
]


def test_check_gold_gives_each_problem_exactly_in_item_then_gold_order() -> None:
    assert ds.check_gold(CHECKED, BROKEN) == BROKEN_LINES


def test_check_gold_without_resolving_leaves_out_where_pointers_point() -> None:
    assert ds.check_gold(CHECKED, BROKEN, resolve=False) == [
        line for line in BROKEN_LINES if "points at" not in line
    ]


def test_a_sound_set_checks_clean_and_a_minimum_counts_each_origin() -> None:
    sound = [GoldDecision("g1", "a", (Span(1, 0, 5),), owner=Span(1, 0, 3))]
    assert ds.check_gold(CHECKED, sound) == []
    assert ds.check_gold(CHECKED, sound, origins=("meeting", "chat"), minimum=2) == [
        "origin meeting: 1 gold decisions, fewer than 2",
        "origin meeting: 1 gold decisions naming an owner, fewer than 30",
        "origin meeting: 0 same-decision item pairs, fewer than 30",
        "origin chat: 0 gold decisions, fewer than 2",
        "origin chat: 0 gold decisions naming an owner, fewer than 30",
        "origin chat: 0 same-decision item pairs, fewer than 30",
    ]
