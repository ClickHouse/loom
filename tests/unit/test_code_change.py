"""How a search moves down a memory that is undecided or applies elsewhere: with
`code_change.rank_down`, as one whose code changed."""

from __future__ import annotations

from datetime import datetime

import pytest

from server.memory.api.models_search import _MemorySearchHit
from server.memory.domain import code_change
from tests.unit._search_pages_fakes import search_hit


@pytest.mark.parametrize("stored", ["a" * 64, b"a" * 64])
@pytest.mark.parametrize("verified", ["a" * 64, b"a" * 64, b"b" * 64, b"\0" * 64])
@pytest.mark.parametrize("who", ["human:reviewer", "process:runner"])
def test_only_a_current_human_review_holds_the_match(
    stored: str | bytes, verified: str | bytes, who: str
) -> None:
    reviewed = datetime(2025, 1, 1)
    row = {"sha": stored, "verified_sha256": verified, "verified_at": reviewed, "verified_by": who}
    same = verified in ("a" * 64, b"a" * 64)
    assert code_change.held(row) is (same and who == "human:reviewer")
    assert code_change.clear_times(row) == (None, reviewed if same else None)


def _ranked(keys: str, *, down: str = "") -> list[_MemorySearchHit]:
    hits = [search_hit(key, 0.9 - i / 10) for i, key in enumerate(keys)]
    for hit in hits:
        hit._elsewhere_ranked_down = hit.memory_key in down
    return hits


def _keys(hits: list[_MemorySearchHit]) -> str:
    return "".join(h.memory_key for h in hits)


def test_a_row_of_elsewhere_moves_below_the_next_places_and_says_so() -> None:
    hits = _ranked("abcde", down="a")
    assert [h.memory_key for h in hits if code_change.marked_down(h)] == ["a"]
    out = code_change.rank_down(hits, 3)
    assert _keys(out) == "bcdae"
    assert out[3].score_components["not_here_places"] == -3.0
    assert out[2].rank_score > out[3].rank_score > out[4].rank_score
    assert [h.memory_key for h in out if code_change.moved_places(h)] == ["a"]
    # its mark is spent: a merge that moves rows again leaves it where it is
    assert _keys(code_change.rank_down(out, 3)) == "bcdae"


def test_a_row_with_two_marks_moves_once_and_names_both() -> None:
    hits = _ranked("abcde", down="a")
    hits[0]._code_ranked_down = True
    out = code_change.rank_down(hits, 3)
    assert _keys(out) == "bcdae"
    moved = out[3].score_components
    assert (moved["code_changed_places"], moved["not_here_places"]) == (-3.0, -3.0)


def test_places_0_moves_no_row() -> None:
    out = code_change.rank_down(_ranked("abc", down="a"), 0)
    assert _keys(out) == "abc"
    assert not any(code_change.moved_places(h) for h in out)
