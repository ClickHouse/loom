"""A second action must provide evidence beyond the observation."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from hashlib import sha256

import pytest
from loom import file_linked_preview as preview
from loom.file_passage_links import Link, Links
from loom.file_passage_pairs import Evidence, select
from loom.file_passage_terms import Document, Routine
from loom.file_passages import Layout, Match, _score

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_A, _B, _C = "a.py", "b.py", "c.py"
_SAVE = sha256(b"save").digest()
_SEND = sha256(b"send").digest()
_SHARED = sha256(b"record").digest()
_TERMS = frozenset({_SAVE, _SHARED}), frozenset({_SEND, _SHARED})


def _rank(a: float, b: float, c: float) -> list[Match]:
    rows = [
        Match(p, s, 3 if s else 0, {0: s}, supported=frozenset({0}) if s else frozenset())
        for p, s in ((_A, a), (_B, b), (_C, c))
    ]
    return sorted(rows, key=lambda m: (-m.score, m.path))


def _action_rank(word: bytes, scores: tuple[int, int, int]) -> list[Match]:
    rows = _rank(*scores)
    rows[0] = replace(rows[0], local=1, code_terms=frozenset({word}))
    rows[1] = replace(rows[1], local=2, code_terms=frozenset({word, _SHARED}))
    return rows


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


def test_a_busy_pair_needs_one_call_connecting_both_actions() -> None:
    whole = _rank(10, 9, 8)
    whole[1] = replace(whole[1], windows={0: 9, 3: 6})
    whole[2] = replace(whole[2], windows={0: 8, 5: 6})
    left, right = _rank(0, 10, 0), _rank(7, 5, 10)
    left[0] = replace(left[0], windows={0: 1, 3: 10})
    right[0] = replace(right[0], windows={0: 1, 5: 10})
    # Ignoring an ambiguous pair would promote an unrelated fallback.
    assert select(whole, left, right, whole, _TERMS, {}) == (_A, _B)
    first = replace(_call(_B, _C, b"parse"), left=((3, 4),))
    second = replace(_call(_B, _C, b"load"), right=((5, 6),))
    third = _call(_B, _C, b"visit")
    bridge = replace(third, left=first.left, right=second.right)
    split = _links(first, second, third, replace(bridge, from_left=False))
    assert not select(whole, left, right, whole, _TERMS, split)
    calls = _links(first, second, bridge)
    assert select(whole, left, right, whole, _TERMS, calls) == (_B, _C)
    assert select(whole, right, left, whole, (_TERMS[1], _TERMS[0]), calls) == (_B, _C)
    left[0] = replace(left[0], local=0, literals=2)
    assert not select(whole, left, right, whole, _TERMS, calls)


def test_other_clients_of_an_unnamed_helper_need_a_local_witness() -> None:
    whole = _rank(10, 9, 5)
    left, right = _rank(0, 10, 0), _rank(10, 9, 7)
    right[0] = replace(right[0], windows={0: 7, 4: 10})
    call, rival = _call(_B, _A, b"visit"), _call(_C, _A, b"visit")
    # A stronger link to another symbol can hide a competing caller.
    state = replace(_call(_A, _C, b"index"), kind="state", weight=1.0)
    assert select(whole, left, right, whole, _TERMS, _links(call, state)) == (_A, _B)
    shared = _links(call, rival, state)
    assert not select(whole, left, right, whole, _TERMS, shared)
    other_site = _links(call, replace(rival, left=((4, 5),)), state)
    assert select(whole, left, right, whole, _TERMS, other_site) == (_A, _B)
    outgoing = _links(_call(_A, _B, b"visit"), _call(_C, _B, b"visit"), state)
    assert select(whole, left, right, whole, _TERMS, outgoing) == (_A, _B)
    right[0] = replace(right[0], windows={0: 10})
    assert select(whole, left, right, whole, _TERMS, shared) == (_A, _B)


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


@pytest.mark.parametrize("caller", [_A, _B])
@pytest.mark.parametrize("wins", [False, True])
def test_a_link_repeating_only_the_report_and_subject_cannot_add_a_file(
    caller: str, wins: bool
) -> None:
    retry = sha256(b"retry").digest()
    terms = _TERMS[0] | {retry}, _TERMS[1]
    whole = _rank(10, 6, 1)
    whole[0] = replace(whole[0], code_terms=frozenset({_SAVE, _SEND, _SHARED}))
    left, right = _action_rank(_SAVE, (10, 9, 1)), _action_rank(_SEND, (10, 9, 1))
    left[1] = replace(left[1], code_terms=frozenset({_SHARED, retry}))
    right[1] = replace(right[1], local=1, code_terms=frozenset({_SHARED}))
    if wins:
        right[1] = replace(right[1], score=11, windows={0: 11})
        right.sort(key=lambda m: -m.score)
    call = _call(caller, _B if caller == _A else _A, _SHARED)
    links = _links(call)
    layout = Layout((2, 2, 3), b"\x01\x01\x02", frozenset())
    other = Document(_B, layout, {_SHARED: (0,), retry: (1,), _SEND: (2,)}, b"", bytes(3))
    evidence = Evidence((other,), terms[0] | terms[1], {retry})
    assert not select(whole, left, right, whole, terms, links, evidence=evidence)
    assert not select(whole, right, left, whole, terms[::-1], links, evidence=evidence)
    state = _links(replace(call, kind="state"))
    assert select(whole, left, right, whole, terms, state, evidence=evidence) == (
        (_A, _B) if wins else ()
    )

    # A weaker passage can mention the action in code instead of a string.
    sender = replace(other, layout=replace(layout, code=b"\x01" * 3))
    evidence = replace(evidence, docs=(sender,))
    assert select(whole, left, right, whole, terms, links, evidence=evidence) == (_A, _B)


def test_without_a_link_each_file_needs_support_from_the_observation() -> None:
    whole = _rank(10, 8, 2)
    left, right = _rank(5, 3, 0), _rank(1, 6, 1)
    for observation in (_rank(8, 0, 1), _rank(0, 8, 1)):
        assert not select(whole, left, right, observation, _TERMS, {})


@pytest.mark.parametrize("reverse", [False, True])
def test_a_generic_link_needs_code_evidence_for_each_action(reverse: bool) -> None:
    whole = _rank(10, 6, 1)
    left = _action_rank(_SAVE, (10, 9, 1))
    right = _action_rank(_SEND, (10, 9, 1))
    shared = frozenset({_SHARED})
    left[:2] = [replace(m, local=1, code_terms=shared) for m in left[:2]]
    evidence = Evidence((), _TERMS[0] | _TERMS[1])

    def choose(link: Link) -> tuple[str, ...]:
        links = _links(link)
        if reverse:
            return select(whole, right, left, whole, _TERMS[::-1], links, evidence=evidence)
        return select(whole, left, right, whole, _TERMS, links, evidence=evidence)

    generic = _call(_A, _B, sha256(b"process").digest())
    assert not choose(generic)
    assert choose(replace(generic, kind="state")) == (_A, _B)
    assert choose(_call(_A, _B, _SAVE)) == (_A, _B)
    assert not choose(replace(_call(_A, _B, _SAVE), kind="named"))
    assert not choose(_call(_A, _B, _SHARED))
    assert not choose(_call(_A, _B, _SEND))
    left[1] = replace(left[1], code_terms=frozenset({_SAVE}))
    assert choose(generic) == (_A, _B)


@pytest.mark.parametrize("reverse", [False, True])
def test_a_report_word_alone_cannot_explain_an_action_in_an_unlinked_pair(reverse: bool) -> None:
    whole = _rank(10, 8, 1)
    left = _action_rank(_SAVE, (10, 7, 0))
    right = _action_rank(_SEND, (2, 10, 0))
    receipt = sha256(b"receipt").digest()
    buyer = sha256(b"buyer").digest()
    terms = _TERMS[0], _TERMS[1] | {receipt, buyer}
    evidence = Evidence((), terms[0] | terms[1], {receipt, buyer})
    left[1] = replace(left[1], local=1, code_terms=frozenset({_SHARED}))
    right[1] = replace(right[1], local=1, code_terms=frozenset({_SHARED}))

    def choose(word: bytes) -> tuple[str, ...]:
        right[0] = replace(right[0], code_terms=frozenset({word}))
        if reverse:
            return select(whole, right, left, whole, terms[::-1], {}, evidence=evidence)
        return select(whole, left, right, whole, terms, {}, evidence=evidence)

    assert not choose(receipt)
    assert choose(_SEND) == (_A, _B)

    # Both files can corroborate an action named in the report.
    left[1] = replace(left[1], code_terms=frozenset({_SAVE}))
    right[1] = replace(right[1], code_terms=frozenset({receipt}))
    assert choose(receipt) == (_A, _B)
    assert not choose(buyer)
    assert choose(_SEND) == (_A, _B)


def test_unlinked_files_must_share_the_same_report_word_for_an_action() -> None:
    files = {
        "lib/store.py": (
            "def process(pending_order_batch, buyer):\n"
            "    if pending_order_batch:\n"
            "        save(pending_order_batch)\n"
            "        return stalled(buyer)\n"
        ),
        "lib/content.py": (
            "def present(receipt, pending_order_batch):\n"
            "    if receipt:\n"
            "        save(pending_order_batch)\n"
            "        return render(receipt)\n"
        ),
        **{f"lib/other{n}.py": f"def routine{n}(): return {n}\n" for n in range(4)},
    }
    ask = (
        "Our pending order batch has a stalled buyer receipt. "
        "Where does it save the pending order batch? How does it send the buyer receipt?"
    )
    _check(files, ask, (), links=())
    files["lib/store.py"] = files["lib/store.py"].replace("buyer", "receipt")
    _check(files, ask, ("lib/store.py", "lib/content.py"), links=())


@pytest.mark.parametrize("caller", [_A, _B])
def test_a_link_to_one_action_cannot_explain_a_distant_match_on_the_other(caller: str) -> None:
    whole = _rank(10, 9, 8)
    left, right = _rank(5, 8, 10), _rank(10, 7, 3)
    # The partner's first action is far from the call which matches only the second.
    edge = _call(caller, _B if caller == _A else _A, _SEND)
    assert select(whole, left, right, whole, _TERMS, _links(edge)) == (_A, _B)
    left[1] = replace(left[1], windows={8: 8})
    assert not select(whole, left, right, whole, _TERMS, _links(edge))


def test_a_winning_link_needs_action_support_at_each_endpoint() -> None:
    def ranks(a: float, b: float, c: float) -> preview._Ranks:
        return preview._Ranks({m.path: m for m in _rank(a, b, c)}, 1)

    survey = preview._Survey(ranks(1, 0.9, 0.8), ranks(1, 0.7, 0.6), ranks(0.5, 0.7, 1))
    edge = replace(_call(_B, _C, _SHARED), right=((1, 2),))
    # A high scoring report window at the target is unrelated to either action.
    whole = dict(survey.whole.files)
    whole[_C] = replace(whole[_C], windows={0: 0.7, 1: 0.8})
    trial = survey._replace(whole=preview._Ranks(whole, 1))
    assert preview._connection(trial, edge, {_A, _B, _C}, _A, set()) is None
    assert preview._connection(survey, _call(_B, _C, _SHARED), {_A, _B, _C}, _A, set())


@pytest.mark.parametrize("target, caller", [(_A, _B), (_B, _A)])
def test_an_unmentioned_shared_helper_must_identify_the_call(target: str, caller: str) -> None:
    def ranks(peak: str) -> preview._Ranks:
        files = {
            p: Match(p, 1 if p == peak else 0.5, 2, {0: 1 if p == peak else 0.5})
            for p in (_A, _B, _C)
        }
        return preview._Ranks(files, 1)

    survey = preview._Survey(ranks(target), ranks(caller), ranks(target))
    edge = _call(caller, target, _SHARED)
    competitor = _call(_C, target, _SHARED)
    links = _links(edge, competitor)
    assert not preview._ambiguous(survey, edge, links, set())
    first = dict(survey.first.files)
    first[caller] = replace(first[caller], windows={0: 0.6, 2: 1})
    first[target] = replace(first[target], windows={5: 0.5})
    separate = survey._replace(first=preview._Ranks(first, 1))
    assert preview._ambiguous(separate, edge, links, set())
    assert not preview._ambiguous(separate, edge, links, {_SHARED})
    assert not preview._ambiguous(separate, edge, _links(edge), set())
    assert not preview._ambiguous(separate._replace(whole=ranks(caller)), edge, links, set())


@pytest.mark.parametrize("caller", [_A, _B])
@pytest.mark.parametrize("reverse", [True, False])
def test_a_generic_link_needs_the_winning_code_terms_at_the_call(
    caller: str, reverse: bool
) -> None:
    whole = _rank(10, 9, 8)
    left, right = _rank(5, 8, 10), _rank(10, 7, 3)
    edge = _call(caller, _B if caller == _A else _A, sha256(b"helper").digest())

    def choose(near: frozenset[int], link: Link = edge, at_call: float = 4) -> tuple[str, ...]:
        left[1] = replace(left[1], windows={0: at_call, 8: 8}, supported=near)
        if reverse:
            return select(whole, right, left, whole, (_TERMS[1], _TERMS[0]), _links(link))
        return select(whole, left, right, whole, _TERMS, _links(link))

    assert not choose(frozenset({8}))
    assert not choose(frozenset({8}), at_call=5)
    assert choose(frozenset({8}), at_call=6) == (_A, _B)
    assert choose(frozenset({0, 8})) == (_A, _B)
    specific = replace(edge, symbol=_SAVE, terms=frozenset({_SAVE}))
    assert choose(frozenset({8}), specific) == (_A, _B)
    left[2] = replace(left[2], local=0)
    assert choose(frozenset({8})) == (_A, _B)


def test_shared_words_in_a_comment_cannot_repeat_an_executable_match() -> None:
    # Three copies of the same two terms. Only the middle one has its
    # second term outside code. Windows each cover two adjacent sections.
    layout = Layout((2, 4, 6, 8, 10, 12), bytes([1, 1, 0, 0, 1, 0, 0, 0, 1, 1, 0, 0]), frozenset())
    doc = Document(_A, layout, {_SAVE: (0, 4, 8), _SEND: (1, 5, 9)}, b"", bytes(6))
    match = _score(doc, {_SAVE: 1.0, _SEND: 1.0}, code_only=False)
    assert match.local == 2
    assert match.code_terms == frozenset({_SAVE, _SEND})
    assert match.supported == frozenset({0, 3, 4})
    assert match.windows[1] > 0 and match.windows[2] > 0


def test_a_distant_second_action_cannot_pull_in_an_unrelated_caller() -> None:
    whole = _rank(10, 6, 1)
    left, right = _rank(10, 5, 1), _rank(6, 10, 1)
    edge = _call(_B, _A, sha256(b"helper").digest())
    assert select(whole, left, right, whole, _TERMS, _links(edge)) == (_A, _B)
    # The caller's best match is in another routine. Its call site has
    # only a weak match and the leading file already covers both actions.
    right[0] = replace(right[0], windows={0: 3, 8: 10}, supported=frozenset({8}))
    assert select(whole, left, right, whole, _TERMS, _links(edge)) == (_A,)
    right[0] = replace(right[0], windows={0: 5, 8: 10})
    assert not select(whole, left, right, whole, _TERMS, _links(edge))


@pytest.mark.parametrize("target,caller", [(_A, _B), (_B, _A)])
def test_a_caller_matching_only_elsewhere_cannot_veto_a_coherent_target(
    target: str, caller: str
) -> None:
    def hit(path: str, score: float, start: int, *words: bytes, at_call: float = 0) -> Match:
        windows = {start: score}
        if at_call:
            windows[0] = at_call
        return Match(
            path,
            score,
            len(words),
            windows,
            supported=frozenset({start}),
            code_terms=frozenset(words),
        )

    symptom = sha256(b"retry").digest()
    edge = _call(caller, target, sha256(b"process").digest())
    # The report matches the definition. Both actions occur together farther
    # down in the same file. The caller's strongest passages all miss the call.
    whole = [
        hit(target, 10, 0, symptom, _SAVE),
        hit(caller, 6, 2, symptom, _SAVE, _SHARED, at_call=5),
    ]
    left = [hit(target, 10, 4, _SAVE, _SHARED), hit(caller, 5, 2, _SAVE, _SHARED)]
    right = [hit(caller, 10, 7, _SEND, _SHARED, at_call=5), hit(target, 6, 4, _SEND)]
    links = _links(edge)
    caller_doc = Document(
        caller, Layout((1,), b"\x01", frozenset()), {symptom: (0,)}, b"", bytes(1)
    )
    evidence = Evidence((caller_doc,), {symptom, _SAVE, _SEND, _SHARED})
    assert select(whole, left, right, whole, _TERMS, links, evidence=evidence) == (target,)
    assert select(whole, right, left, whole, _TERMS[::-1], links, evidence=evidence) == (target,)
    assert not select(
        whole,
        left,
        right,
        whole,
        _TERMS,
        _links(_call(target, caller, edge.symbol)),
        evidence=evidence,
    )
    assert not select(whole, left, right, whole, _TERMS, links)
    novel = sha256(b"retry_elsewhere").digest()
    unique = replace(caller_doc, positions={novel: (0,)})
    assert not select(
        whole, left, right, whole, _TERMS, links, evidence=Evidence((unique,), {novel})
    )
    tied_report = [whole[0], replace(whole[1], score=10)]
    assert not select(whole, left, right, tied_report, _TERMS, links, evidence=evidence)
    nearby = [whole[0], hit(caller, 6, 0, symptom, _SEND)]
    assert not select(nearby, left, right, whole, _TERMS, links, evidence=evidence)

    # A match on another link, even in the opposite direction, still counts.
    other = _call(target, caller, sha256(b"prepare").digest())
    sites = ((7, 8),)
    other = replace(other, left=sites, right=sites)
    assert not select(whole, left, right, whole, _TERMS, _links(edge, other), evidence=evidence)
    separate = [right[0], hit(target, 6, 6, _SEND)]
    assert not select(whole, left, separate, whole, _TERMS, links, evidence=evidence)
    shared = [right[0], hit(target, 6, 4, _SHARED)]
    assert not select(whole, left, shared, whole, _TERMS, links, evidence=evidence)
    away = [hit(target, 10, 5, symptom, _SAVE, at_call=8), whole[1]]
    assert not select(away, left, right, whole, _TERMS, links, evidence=evidence)
    tied = [replace(right[0], windows={0: 6, 7: 10}), right[1]]
    assert not select(whole, left, tied, whole, _TERMS, links, evidence=evidence)

    # Another plausible partner makes the single-file answer ambiguous.
    whole.append(hit(_C, 6, 1, symptom, _SEND))
    left.insert(1, hit(_C, 9, 1, _SAVE))
    right.insert(1, hit(_C, 8, 1, _SEND))
    assert not select(whole, left, right, whole, _TERMS, links, evidence=evidence)


@pytest.mark.parametrize("peak", [3.0, 3.0000000000000004])
def test_normalizing_each_score_cannot_break_a_tie_at_the_link(peak: float) -> None:
    whole = _rank(10, 9, 8)
    left, right = _rank(3, 4, 5), _rank(10, 7, 3)
    edge = _call(_A, _B, sha256(b"helper").digest())
    left[1] = replace(left[1], windows={0: peak, 8: 4}, supported=frozenset({8}))
    assert not select(whole, left, right, whole, _TERMS, _links(edge))


def test_two_isolated_terms_do_not_rule_out_a_caller_matching_the_report() -> None:
    whole = _rank(10, 4, 1)
    left, right = _rank(10, 0, 0), _rank(10, 0, 0)
    left[0] = replace(left[0], local=1)
    right[0] = replace(right[0], local=1, windows={5: 10}, supported=frozenset({5}))
    caller = _links(_call(_B, _A, _SHARED))
    outgoing = _links(_call(_A, _B, _SHARED))
    assert not select(whole, left, right, whole, _TERMS, caller)
    assert select(whole, left, right, whole, _TERMS, outgoing) == (_A,)
    assert select(whole, left, right, _rank(9, 0, 2), _TERMS, caller) == (_A,)
    right[0] = replace(right[0], windows={0: 8, 5: 10}, supported=frozenset({0, 5}))
    assert select(whole, left, right, whole, _TERMS, caller) == (_A,)


def test_the_caller_need_not_be_the_first_file_in_a_tie() -> None:
    whole = _rank(10, 4, 4)
    left, right = _rank(10, 0, 0), _rank(10, 0, 0)
    left[0] = replace(left[0], local=1)
    right[0] = replace(right[0], local=1, windows={3: 10}, supported=frozenset({3}))
    edges = _links(_call(_A, _B, _SHARED), _call(_C, _A, _SHARED))
    assert not select(whole, left, right, whole, _TERMS, edges)


@pytest.mark.parametrize("reverse", [True, False])
def test_a_stronger_state_link_does_not_hide_an_incoming_call(reverse: bool) -> None:
    whole = _rank(10, 4, 1)
    left, right = _rank(10, 0, 0), _rank(10, 0, 0)
    left[0] = replace(left[0], local=1)
    right[0] = replace(right[0], local=1, windows={3: 10}, supported=frozenset({3}))
    caller = _call(_B, _A, _SHARED)
    state = replace(caller, kind="state", weight=1.2)
    edges = _links(state, caller) if reverse else _links(caller, state)
    assert not select(whole, left, right, whole, _TERMS, edges)
    assert select(
        whole, left, right, whole, _TERMS, _links(state, replace(caller, weight=0.1))
    ) == (_A,)


def test_a_repeated_subject_at_the_call_does_not_explain_either_action() -> None:
    files = {
        "lib/front.py": "from .send import process\n\ndef retry(parcel):\n    return process(parcel)\n",
        "lib/send.py": (
            "def process(data):\n"
            "    if duplicate(data):\n"
            "        raise ValueError()\n"
            "    archive(data)\n"
            "    return publish(data)\n"
        ),
        **{f"lib/other{n}.py": f"def routine{n}(): return {n}\n" for n in range(3)},
    }
    sources = _catalog(files).with_sources(files, expected_commit=_REV)
    assert sources is not None
    ask = (
        "We get duplicate notifications after a retry. "
        "Where does it archive the parcel and how does it publish the parcel?"
    )
    assert sources.shortlist(ask, expected_commit=_REV) == ("lib/send.py",)


_LOG_BATCH = '        log("send pending order batch")\n'


def _batch_files(worker: str, step: str, result: str) -> dict[str, str]:
    return {
        "lib/front.py": (
            f"from .work import {worker}\n\n"
            "def retry(pending_order_batch):\n"
            "    if pending_order_batch:\n"
            f"{step}"
            f"        return {worker}(pending_order_batch)\n"
        ),
        "lib/work.py": (
            f"def {worker}(pending_order_batch):\n"
            "    if pending_order_batch:\n"
            "        save(pending_order_batch)\n"
            f"{result}"
        ),
        **{f"lib/other{n}.py": f"def routine{n}(): return {n}\n" for n in range(3)},
    }


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        ("", ("lib/work.py",)),
        (_LOG_BATCH, ()),
        (_LOG_BATCH * 2, ()),
        ("        send(pending_order_batch)\n", ("lib/work.py", "lib/front.py")),
    ],
)
def test_logging_an_action_cannot_add_a_forwarder_to_the_shortlist(
    step: str, expected: tuple[str, ...]
) -> None:
    files = _batch_files("process", step, "        return send(pending_order_batch)\n")
    ask = (
        "Our pending order batch arrives twice. "
        "Where does it save the pending order batch? How does it send the pending order batch?"
    )
    _check(files, ask, expected)


@pytest.mark.parametrize("worker", ["process", "process_batch", "save_batch"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("logs", [1, 2])
def test_a_call_naming_the_subject_or_the_other_action_cannot_explain_a_log(
    worker: str, reverse: bool, logs: int
) -> None:
    files = _batch_files(
        worker, _LOG_BATCH * logs, _LOG_BATCH + "        return pending_order_batch\n"
    )
    save = "Where does it save the pending order batch?"
    send = "How does it send the pending order batch?"
    questions = (send, save) if reverse else (save, send)
    _check(files, "Our pending order batch arrives twice. " + " ".join(questions), ())


def test_one_term_per_question_cannot_settle_a_choice_against_an_incoming_call() -> None:
    whole = _rank(10, 6, 1)
    left, right = _action_rank(_SAVE, (10, 7, 0)), _action_rank(_SEND, (10, 7, 0))
    caller = _links(_call(_B, _A, _SHARED))
    outgoing = _links(_call(_A, _B, _SHARED))
    assert not select(whole, left, right, whole, _TERMS, caller)
    assert select(whole, left, right, whole, _TERMS, outgoing) == (_A,)
    assert select(whole, left, right, _rank(9, 0, 2), _TERMS, caller) == (_A,)
    # Either question can match only the shared subject.
    for action in (left, right):
        original = action[1]
        action[1] = replace(original, local=1, code_terms=frozenset({_SHARED}))
        assert select(whole, left, right, whole, _TERMS, caller) == (_A,)
        action[1] = original
    # A comment matching one question does not support both actions in code.
    original = right[1]
    right[1] = replace(original, local=0, code_terms=frozenset(), supported=frozenset())
    assert select(whole, left, right, whole, _TERMS, caller) == (_A,)
    right[1] = original
    left[0] = replace(left[0], local=2, code_terms=_TERMS[0])
    assert select(whole, left, right, whole, _TERMS, caller) == (_A,)


@pytest.mark.parametrize("lead", [_A, _C])
def test_a_shared_passage_needs_a_comparable_witness_at_the_call(lead: str) -> None:
    scores = (10, 7, 0) if lead == _A else (0, 7, 10)
    whole = _rank(*scores)
    left, right = _action_rank(_SAVE, scores), _action_rank(_SEND, scores)
    whole[1] = replace(whole[1], windows={2: 7}, supported=frozenset({2}))
    edge = _call(_B, lead, _SHARED)
    site = ((2, 4),)
    calls = _links(replace(edge, left=site) if edge.from_left else replace(edge, right=site))
    # One question has only a weaker match at the call. The winning terms
    # occur in another routine, even though the whole file scores well.
    left[1] = replace(left[1], windows={2: 5, 7: 7}, supported=frozenset({7}))
    right[1] = replace(right[1], windows={2: 7}, supported=frozenset({2}))
    assert select(whole, left, right, whole, _TERMS, calls) == (lead,)
    # Two windows overlap the call. Only one has to support both questions.
    left[1] = replace(left[1], windows={2: 5, 3: 7}, supported=frozenset({3}))
    assert select(whole, left, right, whole, _TERMS, calls) == (lead,)
    left[1] = replace(left[1], supported=frozenset({2, 3}))
    assert not select(whole, left, right, whole, _TERMS, calls)


@pytest.mark.parametrize("topic", ["transfer", "invoice transfer"])
def test_a_call_site_can_contain_the_only_send_even_when_another_passage_wins(topic: str) -> None:
    files = {
        "lib/outbox.py": "from .incoming import process\nfrom . import gateway\n\ndef retry(data):\n    return gateway.send(process(data))\n"
        + "\n" * 17
        + "def archive_logs(logs):\n    return gateway.archive(logs)\n"
        + "\n" * 17
        + "def send_receipt(receipt):\n    if receipt:\n        return gateway.send(receipt)\n",
        "lib/incoming.py": "from .store import archive_invoice, MissingReceipt\n\ndef process(original_invoice):\n    if original_invoice:\n        archive_invoice(original_invoice)\n    receipt = original_invoice.receipt()\n    if not receipt or receipt.expired:\n        raise MissingReceipt()\n    return receipt\n",
        **{f"lib/other{n}.py": f"def routine{n}(): return {n}\n" for n in range(3)},
    }
    sources = _catalog(files).with_sources(files, expected_commit=_REV)
    assert sources
    query = f"We had to retry a stalled {topic}. Where does it archive the original invoice? How does it send the receipt?"
    assert not sources.shortlist(query, expected_commit=_REV)


def test_single_file_needs_distinct_code_for_each_action_in_one_passage() -> None:
    shared = {_SAVE, _SEND, _SHARED}
    evidence = Evidence((), shared, {_SHARED})
    whole = _rank(10, 4, 1)
    left = _action_rank(_SAVE, (10, 3, 0))
    right = _action_rank(_SEND, (10, 3, 0))
    whole[0] = replace(whole[0], code_terms=frozenset(shared))
    assert select(whole, left, right, whole, _TERMS, {}, evidence=evidence) == (_A,)
    for repeated in (_SAVE, _SEND):
        symptom = replace(evidence, observation={repeated})
        assert not select(whole, left, right, whole, _TERMS, {}, evidence=symptom)
        # The other action may occur somewhere else in the file.
        scattered = [replace(whole[0], code_terms=frozenset({_SHARED, repeated})), *whole[1:]]
        apart = [replace(right[0], supported=frozenset({8})), *right[1:]]
        assert not select(scattered, left, apart, whole, _TERMS, {}, evidence=evidence)
        assert select(scattered, left, right, whole, _TERMS, {}, evidence=evidence) == (_A,)
    other = [replace(right[0], code_terms=frozenset({_SHARED})), *right[1:]]
    assert not select(whole, left, other, whole, _TERMS, {}, evidence=evidence)


@pytest.mark.parametrize(
    ("call", "nearby", "competitor", "expected"),
    [
        ("Calculator(transfer)", "", "", ("lib/payment.py",)),
        ("Gateway(transfer)", "", "", ()),
        ("Gateway('Calculator', transfer)", "", "", ()),
        ("Calculator(transfer)", "", "def calculation(): return 0\n", ()),
        ("Gateway(transfer)", "from .tax import Calculator\n", "", ()),
        ("Gateway(transfer)", "from .tax import (\n    Calculator,\n)\n", "", ()),
        ("Gateway(transfer)", "alias = Calculator\n", "", ()),
        ("Gateway(transfer)", "class Calculator(Base): pass\n", "", ()),
        ("Gateway(transfer)", "class \\\n    Calculator(Base): pass\n", "", ()),
        ("Gateway(transfer)", "match value:\n    case Calculator(): pass\n", "", ()),
        ("Calculator(transfer)", "from .tax import Calculator\n", "", ("lib/payment.py",)),
    ],
)
def test_a_file_that_only_repeats_the_setup_cannot_win_a_second_location(
    call: str, nearby: str, competitor: str, expected: tuple[str, ...]
) -> None:
    assert _payment(call, nearby, competitor) == expected


def _payment(call: str, nearby: str, competitor: str, extra: str = "") -> tuple[str, ...]:
    files = {
        "lib/queue.py": (
            "def retry(stalled, transfer, batch, receipt):\n" + extra + "    if stalled:\n"
            "        prepare(transfer, batch)\n"
            "    return retry_transfer(stalled, batch, receipt)\n"
        ),
        "lib/payment.py": (
            "def calculation(invoice):\n"
            "    if invoice:\n"
            "        return invoice.calculation()\n"
            "    return 0\n" + "\n" * 24 + nearby + "def process(transfer, receipt):\n"
            "    if receipt:\n"
            f"        return {call}.publish_receipt(receipt)\n"
            "    return None\n"
        ),
        **{f"lib/other{n}.py": f"def routine{n}(): return {n}\n" for n in range(4)},
    }
    if competitor:
        files["lib/other0.py"] = competitor
    sources = _catalog(files, links=()).with_sources(files, expected_commit=_REV)
    assert sources
    query = "I retry a stalled transfer. Why does the calculation fail? How does it publish the receipt?"
    return sources.shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize(
    "nearby",
    [
        "from .calculation import Calculator\n",
        "from .tax import calculation\n",
        "class Calculation(Base): pass\n",
        "def calculation(): pass\n",
        "calculation = 0\n",
    ],
)
def test_an_exact_action_name_cannot_replace_the_missing_call(nearby: str) -> None:
    extra = "    retry_stalled_transfer(stalled)\n"
    assert not _payment("Gateway(transfer)", nearby, "", extra)
    assert _payment("Calculator(transfer)", nearby, "", extra) == ("lib/payment.py",)


@pytest.mark.parametrize(
    ("nearby", "operation", "expected"),
    [
        ("from .printer import print_label\n", "run()", ()),
        ("class PrintLabel(Base): pass\n", "run(label)", ()),
        ("def other(label): return print_label(label)\n", "run(label)", ()),
        ("", "print_label(label)", ("lib/labels.py",)),
    ],
)
def test_a_role_call_also_needs_an_independent_second_action(
    nearby: str, operation: str, expected: tuple[str, ...]
) -> None:
    files = {
        "lib/jobs.py": (
            "def retry(stalled, shipment, batch, label):\n"
            "    if stalled:\n"
            "        prepare(shipment, batch)\n"
            "    return retry_shipment(stalled, batch, label)\n"
        ),
        "lib/labels.py": (
            "def selection(invoice):\n"
            "    if invoice:\n"
            "        return invoice.selection()\n"
            "    return 0\n" + "\n" * 24 + nearby + "def process(shipment, label):\n"
            "    if label:\n"
            f"        return Selector(shipment).{operation}\n"
            "    return None\n"
        ),
        **{f"lib/other{n}.py": f"def routine{n}(): return {n}\n" for n in range(4)},
    }
    sources = _catalog(files, links=()).with_sources(files, expected_commit=_REV)
    assert sources
    query = "I retry a stalled shipment. Why does the selection fail? How does it print the label?"
    assert sources.shortlist(query, expected_commit=_REV) == expected


@pytest.mark.parametrize(
    ("nearby", "argument", "result", "expected"),
    [
        ("", "weight", "price", ("lib/shipping.py",)),
        ("", "size", "price", ()),
        ("", "weight", "tax", ()),
        ("if enabled:\n    price = 100\n", "weight", "tax", ()),
        ("class Config:\n    if enabled:\n        price = 100\n", "weight", "tax", ()),
        ("def other():\n    if enabled:\n        price = 100\n", "weight", "tax", ()),
        ("def other():\n    if over_limit(weight):\n        price = 100\n", "weight", "tax", ()),
    ],
)
def test_a_call_input_and_local_write_need_distinct_requested_terms(
    nearby: str, argument: str, result: str, expected: tuple[str, ...]
) -> None:
    files = {
        "lib/jobs.py": (
            "def retry(stalled, shipment, batch, price):\n"
            "    if stalled:\n"
            "        prepare(shipment, batch)\n"
            "    return retry_shipment(stalled, batch, price)\n"
        ),
        "lib/shipping.py": (
            "def selection(invoice):\n"
            "    if invoice:\n"
            "        return invoice.selection()\n"
            "    return 0\n" + "\n" * 24 + nearby + "def process(shipment, weight, size, price):\n"
            "    method = Selector(shipment)\n"
            f"    if over_limit({argument}):\n"
            f"        {result} = method.fee\n"
            "    return price\n"
        ),
        **{f"lib/other{n}.py": f"def routine{n}(): return {n}\n" for n in range(4)},
    }
    sources = _catalog(files, links=()).with_sources(files, expected_commit=_REV)
    assert sources
    query = "I retry a stalled shipment. Why does the selection fail? How does the weight affect the price?"
    assert sources.shortlist(query, expected_commit=_REV) == expected


def test_an_unlinked_challenger_needs_a_unique_active_passage_for_both_actions() -> None:
    symptom = sha256(b"retry").digest()
    role = sha256(b"writer").digest()
    whole = _rank(10, 9, 3)
    whole[1] = replace(whole[1], code_terms=frozenset({symptom, _SAVE, _SEND}))
    left, right = _action_rank(_SAVE, (0, 10, 1)), _action_rank(_SEND, (6, 10, 1))
    setup = Document(_A, Layout((1,), b"\x01", frozenset()), {_SEND: (0,)}, b"", b"\x01")
    routine = Routine(frozenset({(role, 0)}), frozenset({(_SEND, 0, "call")}))
    target = Document(
        _B,
        Layout((3,), b"\x01" * 3, frozenset()),
        {symptom: (0,), _SAVE: (1,), _SEND: (2,)},
        b"",
        b"\x01",
        routines=(routine,),
    )

    def choose(
        lead: Document = setup,
        candidate: Document = target,
        links: Links | None = None,
        ranking: list[Match] = whole,
    ) -> tuple[str, ...]:
        evidence = Evidence((lead, candidate), {symptom, _SAVE, _SEND}, {symptom}, ((_SAVE, role),))
        return select(ranking, left, right, whole, _TERMS, links or {}, evidence=evidence)

    assert choose() == (_B,)
    assert not choose(candidate=replace(target, routines=()))
    no_role = replace(routine, role_calls=frozenset())
    no_action = replace(routine, action_uses=frozenset())
    assert not choose(candidate=replace(target, routines=(no_role, no_action)))
    distant = replace(routine, action_uses=frozenset({(_SEND, 2, "call")}))
    assert not choose(candidate=replace(target, routines=(distant,)))
    assert not choose(candidate=replace(target, active=b"\x00"))
    # A call or another action in the leading file gives it independent support.
    assert choose(links=_links(_call(_A, _B, _SEND))) == (_A, _B)
    assert choose(replace(setup, positions={_SAVE: (0,), _SEND: (0,)})) == (_A, _B)
    a, b, c = whole
    assert not choose(ranking=[replace(a, local=0), b, c])
    assert not choose(ranking=[a, replace(b, score=10), c])
    assert not choose(ranking=[a, b, replace(c, score=8.5)])
    left[1] = replace(left[1], score=10)
    assert not choose()
