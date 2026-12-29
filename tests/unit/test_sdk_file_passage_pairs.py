"""A second action must provide evidence beyond the observation."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from hashlib import sha256

import pytest
from loom.file_passage_links import Link, Links
from loom.file_passage_pairs import select
from loom.file_passages import Match

_A, _B, _C = "a.py", "b.py", "c.py"
_SAVE = sha256(b"save").digest()
_SEND = sha256(b"send").digest()
_SHARED = sha256(b"record").digest()
_TERMS = frozenset({_SAVE, _SHARED}), frozenset({_SEND, _SHARED})


def _rank(a: float, b: float, c: float) -> list[Match]:
    rows = [Match(p, s, 3 if s else 0, {0: s}) for p, s in ((_A, a), (_B, b), (_C, c))]
    return sorted(rows, key=lambda m: (-m.score, m.path))


def _call(source: str, target: str, symbol: bytes) -> Link:
    a, b = sorted((source, target))
    return Link(a, b, ((0, 1),), ((0, 1),), "typed", 0.85, symbol, frozenset({symbol}), source == a)


def _links(*edges: Link) -> Links:
    groups: dict[tuple[str, str], list[Link]] = defaultdict(list)
    for edge in edges:
        groups[edge.a, edge.b].append(edge)
    return {pair: tuple(group) for pair, group in groups.items()}


def test_each_request_must_contribute_and_have_a_complete_ranking() -> None:
    whole = _rank(10, 8, 2)
    left, right = _rank(5, 3, 0), _rank(1, 6, 1)
    assert select(whole, left, right, whole, _TERMS, {}) == (_A, _B)
    assert select(whole, right, left, whole, (_TERMS[1], _TERMS[0]), {}) == (_A, _B)
    assert not select(whole, left, right, whole, ({_SHARED}, {_SHARED, _SAVE}), {})
    assert not select(whole, [], right, whole, _TERMS, {})
    assert not select(whole, left, right[:-1], whole, _TERMS, {})
    assert not select(whole, left, right, whole[:-1], _TERMS, {})
    assert not select(whole, left, right, [], _TERMS, {})
    assert not select(_rank(2, 1, 0), left, right, whole, _TERMS, {})


def test_an_unlinked_partner_must_improve_both_requests_on_average() -> None:
    whole = _rank(10, 8, 2)
    left, right = _rank(9, 10, 0), _rank(10, 2, 1)
    assert select(whole, left, right, whole, _TERMS, {}) == (_A,)
    whole[0] = replace(whole[0], local=1)
    assert not select(whole, left, right, whole, _TERMS, {})


def test_a_named_action_can_corroborate_a_weak_receipt_call() -> None:
    whole = _rank(10, 3, 4)
    left, right = _rank(6, 5, 1), _rank(6, 1, 1)
    edge = replace(_call(_A, _B, _SAVE), weight=0.35)
    assert select(whole, left, right, whole, _TERMS, _links(edge)) == (_A, _B)
    for weaker in (replace(edge, kind="named"), replace(edge, right=((2, 3),))):
        assert select(whole, left, right, whole, _TERMS, _links(weaker)) == (_A,)


def test_a_rare_write_and_read_can_corroborate_the_partner() -> None:
    whole = _rank(10, 4, 2)
    left, right = _rank(6, 6, 1), _rank(4, 1, 1)
    edge = replace(_call(_A, _B, _SAVE), kind="state", weight=0.5, terms=frozenset())
    assert select(whole, left, right, whole, _TERMS, _links(edge)) == (_A, _B)
    assert select(whole, left, right, whole, _TERMS, _links(replace(edge, weight=0.49))) == (_A,)


def test_decline_close_partners_and_multiple_clients_of_the_same_symbol() -> None:
    whole = _rank(10, 8, 8)
    left, right = _rank(6, 4, 4), _rank(1, 6, 6)
    assert not select(whole, left, right, whole, _TERMS, {})
    shared = _links(_call(_B, _A, _SAVE), _call(_C, _A, _SAVE))
    assert not select(_rank(10, 8, 7.7), left, right, whole, _TERMS, shared)


def test_the_second_action_can_rule_out_a_strong_observation() -> None:
    whole = _rank(10, 7, 4)
    left, right = _rank(5, 6, 1), _rank(0.1, 0.5, 7)
    assert not select(whole, left, right, whole, _TERMS, _links(_call(_A, _B, _SAVE)))


def test_two_distinct_call_names_can_explain_a_pair_outside_the_leader() -> None:
    whole = _rank(10, 8, 7)
    left, right = _rank(7, 8, 2), _rank(8, 2, 7)
    calls = _links(_call(_B, _C, _SAVE), _call(_B, _C, _SEND))
    assert select(whole, left, right, whole, _TERMS, calls) == (_B, _C)
    repeated = replace(_call(_B, _C, _SAVE), terms=frozenset({_SAVE, _SEND}))
    assert select(whole, left, right, whole, _TERMS, _links(repeated, repeated)) == (_A,)


def test_shared_vocabulary_cannot_link_both_requests() -> None:
    whole = _rank(10, 8, 7)
    left, right = _rank(7, 8, 2), _rank(8, 2, 7)
    calls = _links(_call(_B, _C, _SHARED), _call(_B, _C, _SEND))
    assert select(whole, left, right, whole, _TERMS, calls) == (_A,)


def test_reciprocal_local_calls_distinguish_a_helper_from_a_parallel_client() -> None:
    whole = _rank(10, 9, 6)
    left, right = _rank(4, 6, 2), _rank(5, 2, 6)
    shared = _call(_B, _A, _SHARED), _call(_C, _A, _SHARED)
    assert select(whole, left, right, whole, _TERMS, _links(*shared)) == (_A, _B)
    back = _call(_A, _C, _SAVE)
    assert select(whole, left, right, whole, _TERMS, _links(*shared, back)) == (_A, _C)
    conflict = _links(*shared, back, _call(_A, _B, _SAVE))
    assert not select(whole, left, right, whole, _TERMS, conflict)


@pytest.mark.parametrize("missing", [False, True])
def test_displacing_the_leader_requires_an_unexplained_action(missing: bool) -> None:
    whole = _rank(10, 8, 7)
    left, right = _rank(0 if missing else 7, 8, 1), _rank(8, 1, 7)
    calls = _links(*(_call(_C, _B, bytes([i])) for i in range(3)))
    assert select(whole, left, right, whole, _TERMS, calls) == ((_B, _C) if missing else (_A,))


def test_constructor_requires_the_observed_caller_and_a_named_destination() -> None:
    whole = _rank(10, 4, 6)
    left, right = _rank(10, 6, 1), _rank(10, 1, 2)
    context = _rank(8, 7, 0)
    edge = replace(_call(_B, _A, _SAVE), kind="construct")
    assert select(whole, left, right, context, _TERMS, _links(edge)) == (_A, _B)
    assert select(whole, left, right, whole, _TERMS, _links(edge)) == (_A,)
    for weaker in (replace(edge, from_left=True), replace(edge, terms=frozenset({_SHARED}))):
        assert select(whole, left, right, context, _TERMS, _links(weaker)) == (_A,)


def test_an_unlinked_tie_on_both_actions_is_not_a_second_location() -> None:
    whole = _rank(10, 8, 1)
    tied = _rank(6, 6, 1)
    assert not select(whole, tied, tied, whole, _TERMS, {})


def test_coincident_comment_matches_do_not_support_a_pair() -> None:
    whole = _rank(10, 8, 2)
    whole[1] = replace(whole[1], local=0)
    left, right = _rank(5, 3, 0), _rank(1, 6, 1)
    assert not select(whole, left, right, whole, _TERMS, _links(_call(_A, _B, _SEND)))


def test_without_an_observation_only_a_strong_local_connection_qualifies() -> None:
    whole = _rank(10, 8, 2)
    left, right = _rank(5, 3, 0), _rank(1, 6, 1)
    call = _call(_A, _B, _SAVE)
    assert select(whole, left, right, [], _TERMS, _links(call)) == (_A, _B)
    assert not select(whole, left, right, [], _TERMS, _links(replace(call, weight=0.45)))


@pytest.mark.parametrize("kind", ["named", "typed"])
def test_an_incidental_call_must_not_choose_a_neighbor_that_loses_both_actions(kind: str) -> None:
    whole = _rank(10, 7, 4)
    a, b = _rank(10, 9, 1), _rank(10, 8, 3)
    edge = replace(
        _call(_A, _B, _SHARED),
        weight=0.52,
        kind="typed" if kind == "typed" else "named",
        terms=frozenset(),
    )
    assert not select(whole, a, b, whole, _TERMS, _links(edge))


def test_a_close_competitor_can_prevent_an_unsupported_single() -> None:
    whole = _rank(10, 8.5, 2)
    assert not select(whole, _rank(9, 8, 1), _rank(10, 2, 1), whole, _TERMS, {})


def test_without_a_link_each_file_needs_support_from_the_observation() -> None:
    whole = _rank(10, 8, 2)
    left, right = _rank(5, 3, 0), _rank(1, 6, 1)
    for observation in (_rank(8, 0, 1), _rank(0, 8, 1)):
        assert not select(whole, left, right, observation, _TERMS, {})


@pytest.mark.parametrize("caller", [_A, _B])
def test_a_link_to_one_action_cannot_explain_a_distant_match_on_the_other(caller: str) -> None:
    whole = _rank(10, 9, 8)
    left, right = _rank(5, 8, 10), _rank(10, 7, 3)
    # The partner's first action is far from the call which matches only the second.
    edge = _call(caller, _B if caller == _A else _A, _SEND)
    assert select(whole, left, right, whole, _TERMS, _links(edge)) == (_A, _B)
    left[1] = replace(left[1], windows={8: 8})
    assert not select(whole, left, right, whole, _TERMS, _links(edge))
