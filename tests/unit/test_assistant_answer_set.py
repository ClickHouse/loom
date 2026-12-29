"""An answer's namespace set: its home namespace first, then the declared names in order,
deduplicated, bounded by the limit and never cut; each name left out is counted once."""

from __future__ import annotations

import pytest

from server.assistant.domain.answer_set import (
    AnswerSet,
    HomeLeftOut,
    OverLimit,
    assemble,
    candidates,
    names_to_check,
)


def test_no_declared_name_reads_the_home_namespace_alone() -> None:
    assert candidates([], home="docs", limit=16) == ("docs",)
    assert candidates([""], home="docs", limit=16) == ("docs",)


def test_names_keep_request_order_without_repeats() -> None:
    declared = ["docs-public", "docs", "docs-public", "docs-guides"]
    assert candidates(declared, home="docs", limit=16) == ("docs", "docs-public", "docs-guides")


def test_more_names_than_the_limit_home_included_are_refused_never_cut() -> None:
    fifteen = [f"ns-{i}" for i in range(15)]
    assert len(candidates(fifteen, home="docs", limit=16)) == 16
    with pytest.raises(OverLimit) as over:
        candidates([*fifteen, "ns-15"], home="docs", limit=16)
    assert (over.value.count, over.value.limit) == (17, 16)
    # Repeats are no names of their own.
    assert len(candidates([*fifteen, *fifteen], home="docs", limit=16)) == 16


def test_assemble_keeps_candidate_order_and_counts_each_name_left_out_once() -> None:
    names = ("docs", "docs-public", "secret", "docs-guides", "gone")
    kept = {"docs-guides", "docs", "docs-public"}
    assert assemble(names, kept, audience="group:eng") == AnswerSet(
        "docs", ("docs", "docs-public", "docs-guides"), 2, "group:eng"
    )
    assert assemble(("docs",), ["docs"], audience="") == AnswerSet("docs", ("docs",))


def test_the_names_the_audience_cut_are_kept_apart_and_counted_as_left_out() -> None:
    """Fails when a cut name joins the set the token reads, is counted twice, or the cut
    holds a name the set reads or one left out for another reason."""
    names = ("docs", "finance", "docs-public", "gone", "people")
    kept = {"docs", "docs-public"}
    got = assemble(names, kept, audience="everyone", cut={"people", "finance", "docs-public"})
    assert got == AnswerSet(
        "docs", ("docs", "docs-public"), 3, "everyone", cut=("finance", "people")
    )
    assert assemble(names, kept, audience="everyone").cut == ()


def test_a_set_without_its_home_namespace_is_refused() -> None:
    with pytest.raises(HomeLeftOut):
        assemble(("docs", "docs-public"), {"docs-public"}, audience="")
    with pytest.raises(HomeLeftOut):
        assemble(("docs",), set(), audience="")


def test_a_claim_on_every_namespace_is_never_checked_and_is_counted() -> None:
    names = candidates(["docs-public", "*", "docs"], home="docs", limit=16)
    assert names == ("docs", "docs-public", "*") and names_to_check(names) == ["docs-public"]
    assert assemble(names, ["docs", "docs-public"], audience="") == AnswerSet(
        "docs", ("docs", "docs-public"), 1
    )
