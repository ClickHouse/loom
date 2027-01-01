"""The shared coverage block of a read reply: when an answer is complete, and when the
audience alone kept it from complete, the fixed summary sentence, the summary view's size
bound, the two dumped shapes, and the digest of who asks."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal, get_args

import pytest

from server.core.past_time import (
    CLOCK_MARGIN_S,
    Gap,
    Instants,
    KindCoverage,
    build_coverage,
    kind_coverage,
    record_bound_ns,
    settle_seconds,
)
from server.core.read_envelope import (
    _FITTING,
    ABSENCE_SENTENCE,
    LEG_REASONS,
    LEG_WORDS,
    LIVE_LEG_WORDS,
    NARROWING_REASONS,
    REASON_WORDS,
    RERANK_CALL_SKIPS,
    RERANK_SKIP_WORDS,
    SUMMARY_NAMES_MAX,
    SUMMARY_VIEW_MAX_CHARS,
    Coverage,
    CoverageNotes,
    LegCoverage,
    LegState,
    NoteReason,
    RerankLeg,
    RerankSkip,
    SourceCoverage,
    SourceNote,
    SourceState,
    VectorLeg,
    coverage_add_leg,
    coverage_note,
    coverage_notes,
    coverage_trim,
    coverage_withhold,
    finish_coverage,
    incomplete_for_audience_alone,
    present_coverage,
    principal_set_digest,
    recheck_words,
    rerank_leg,
    selected_legs,
    summary_sentence,
)

K = datetime(2026, 3, 4, 10, 0, 0, tzinfo=UTC)
PAST_KEYS = {
    "clock",
    "known_as_of",
    "record_defaulted",
    "as_of",
    "namespace",
    "kinds",
    "todays",
    "precision",
    "retention_days",
    "valid_basis",
}


def _leg(leg: str, state: LegState = "searched", reason: str | None = None) -> LegCoverage:
    return LegCoverage(leg=leg, state=state, reason=reason)


def _source(name: str, state: SourceState = "current") -> SourceCoverage:
    return SourceCoverage(
        name=name, kind="web", mode="index", state=state, last_synced_at=K, lag_bound_s=3600
    )


def _finish(cov: Coverage, *, empty: bool = False, **kw: Any) -> Coverage:
    return finish_coverage(cov, empty=empty, view="full", **kw)


def _block(legs: list[LegCoverage] | None = None, **kw: Any) -> Coverage:
    return Coverage(complete=False, summary="", legs=legs or [], **kw)


RULES: list[tuple[str, Coverage, dict[str, Any], bool]] = [
    ("all legs searched", _block([_leg("memory"), _leg("knowledge")]), {}, True),
    (
        "a leg the filters leave out",
        _block([_leg("memory"), _leg("profile", "skipped", "filtered_out")]),
        {},
        True,
    ),
    (
        "a leg that needs a user",
        _block([_leg("memory"), _leg("profile", "skipped", "identity")]),
        {},
        True,
    ),
    (
        "a leg not configured",
        _block([_leg("memory"), _leg("live", "skipped", "not_configured")]),
        {},
        False,
    ),
    ("a fan-out limit", _block([_leg("knowledge", "partial", "fanout_limit")]), {}, False),
    ("a deadline", _block([_leg("conversations", "cut_off", "deadline")]), {}, False),
    ("a failed leg", _block([_leg("tracker", "unavailable", "INTERNAL_ERROR")]), {}, False),
    (
        "a source behind",
        _block([_leg("knowledge")], sources=[_source("wiki"), _source("docs", "behind")]),
        {},
        False,
    ),
    ("a withheld copy", _block([_leg("knowledge")], withheld={"unverified_copy": 1}), {}, False),
    ("a trim alone", _block([_leg("knowledge")], trimmed={"answer_first": 3}), {}, True),
    ("past time incomplete", _block([_leg("memory")]), {"past_complete": False}, False),
    (
        "a composite part whose input found nothing",
        _block([_leg("part:a"), _leg("part:b", "skipped", "input_empty")]),
        {},
        True,
    ),
    (
        "a composite part whose input did not answer",
        _block(
            [_leg("part:a", "cut_off", "deadline"), _leg("part:b", "skipped", "input_unavailable")]
        ),
        {},
        False,
    ),
    ("a part a policy refused", _block([_leg("part:a", "refused", "policy")]), {}, False),
    ("no legs and no sources", _block(), {}, True),
]


@pytest.mark.parametrize(
    ("cov", "kw", "complete"), [r[1:] for r in RULES], ids=[r[0] for r in RULES]
)
def test_complete_follows_the_rules(cov: Coverage, kw: dict[str, Any], complete: bool) -> None:
    """Fails when a narrowed leg or a trim makes an answer incomplete, or when a leg
    not searched, a source not current, a withheld copy or an incomplete past-time read
    leaves it complete."""
    assert _finish(cov, **kw).complete is complete


def test_finish_returns_a_copy() -> None:
    """Fails when finishing changes the block it was given."""
    cov = _block([_leg("knowledge", "cut_off", "deadline")], withheld={"audience": 0})
    before = cov.model_dump()
    finished = finish_coverage(cov, empty=True, view="summary")
    assert cov.model_dump() == before
    assert finished.withheld == {} and finished.summary


def test_the_absence_sentence_follows_empty_and_complete() -> None:
    """The absence rule ends an empty answer and an incomplete one, and only those."""
    whole = _block([_leg("memory")])
    part = _block([_leg("memory"), _leg("knowledge", "cut_off", "deadline")])
    assert _finish(whole, empty=True).summary.endswith(ABSENCE_SENTENCE)
    assert _finish(part, empty=False).summary.endswith(ABSENCE_SENTENCE)
    assert ABSENCE_SENTENCE not in _finish(whole, empty=False).summary


def test_summary_example() -> None:
    """The sentence's clauses in their fixed order and words."""
    cov = _block(
        [
            _leg("memory"),
            _leg("knowledge", "partial", "sources_unread"),
            _leg("tracker", "unavailable", "BACKEND_UNAVAILABLE"),
            _leg("conversations", "cut_off", "deadline"),
            _leg("profile", "skipped", "filtered_out"),
        ],
        sources=[_source(f"src-{i}", "behind") for i in range(7)] + [_source("issues", "paused")],
        withheld={"unverified_copy": 2, "acl_stale": 1, "stale_copy": 1},
        trimmed={"below_floor": 2, "answer_first": 3},
    )
    finished = _finish(cov)
    assert summary_sentence(finished, empty=False) == finished.summary
    assert finished.summary == (
        "Searched memory."
        " Partly searched: documents (source states could not be read)."
        " Not searched: issues and releases (unavailable),"
        " conversations (cut off: ran out of time)."
        " Skipped by the request: the profile (your filters leave it out)."
        " Behind: src-0, src-1, src-2, src-3, src-4 and 2 more. Paused: issues."
        " Withheld: 2 unverified copies, 1 stale copy, 1 with a stale access list."
        " Trimmed by request options: 3 held back by a leading answer,"
        " 2 below the similarity floor."
        f" {ABSENCE_SENTENCE}"
    )


def test_a_partial_leg_reads_partly_searched() -> None:
    """A partial leg has its own clause, never "Not searched"."""
    cov = _block([_leg("knowledge", "partial", "sources_unread"), _leg("tracker", "unavailable")])
    summary = _finish(cov).summary
    assert (
        "Partly searched: documents (source states could not be read)."
        " Not searched: issues and releases (unavailable)."
    ) in summary
    assert "Not searched: documents" not in summary
    coded = _finish(_block([_leg("knowledge", "partial", "BACKEND_UNAVAILABLE")])).summary
    assert "Partly searched: documents." in coded


def test_a_capped_keyword_ranking_reads_partly_searched() -> None:
    """A documents leg whose keyword ranking read a sample: the block is not complete,
    and its summary names the leg partly searched without saying nothing was searched.
    Fails when the reason lacks words, narrows, or the lead contradicts the clause."""
    leg = LegCoverage(leg="knowledge", state="partial", reason="lexical_capped", lexical="capped")
    finished = _finish(_block([leg]), empty=False)
    assert finished.complete is False
    assert "lexical_capped" not in NARROWING_REASONS
    assert finished.summary == (
        "Partly searched: documents (very common words ranked over a sample). " + ABSENCE_SENTENCE
    )


def test_searched_nothing_only_when_legs_are_listed() -> None:
    """A block whose legs were all narrowed away says it searched nothing; a block with
    no legs says nothing about legs."""
    narrowed = _block([_leg("profile", "skipped", "filtered_out")])
    assert _finish(narrowed).summary.startswith("Searched nothing. Skipped by the request:")
    assert _finish(_block()).summary == ""


def test_summary_shows_words_not_codes() -> None:
    """Every leg reason has words, and the sentence uses them: fails when a reason
    lacks words or a code (a reason, an error code or a state) reaches the sentence,
    while the structured leg keeps the code."""
    assert NARROWING_REASONS <= LEG_REASONS
    states = [s for s in get_args(LegState) if s != "searched"]
    for reason in sorted(LEG_REASONS | {"BACKEND_UNAVAILABLE"}):
        for state in states:
            finished = _finish(_block([_leg("knowledge", state, reason)]))
            summary = finished.summary
            assert "_" not in summary and "BACKEND" not in summary, (state, reason, summary)
            assert reason not in summary or reason in REASON_WORDS[reason], (state, reason)
            assert REASON_WORDS.get(reason, "documents") in summary, (state, reason)
            assert finished.legs[0].reason == reason
    # A live source is named on its own when it was not searched.
    missed = _leg("live:status-page", "cut_off", "deadline")
    every_leg = _finish(_block([_leg(name) for name in LEG_WORDS] + [missed]))
    for words in LEG_WORDS.values():
        assert words in every_leg.summary
    assert "live source status-page" in every_leg.summary


def test_the_summary_names_no_namespace_a_leg_lists() -> None:
    """The summary sentence names no namespace, even one a leg lists."""
    shown = "team-docs"
    cov = _block(
        [_leg("knowledge", "partial", "fanout_limit").model_copy(update={"namespaces": [shown]})]
    )
    finished = finish_coverage(cov, empty=True, view="summary")
    assert shown not in finished.summary


def _timed(leg: LegCoverage) -> LegCoverage:
    """`leg` with the counts and timings a search reports."""
    return leg.model_copy(update={"hits": 250, "ms": 1500, "lexical": "bm25", "tier": "hot"})


def _fanned_out(name: str) -> LegCoverage:
    """A leg the fan-out limit cut, naming 200 namespaces of 63 characters."""
    names = [f"{name}-{i:03d}-".ljust(63, "n") for i in range(200)]
    vectors = [VectorLeg(namespace=n, method="hnsw") for n in names]
    return _timed(_leg(name, "partial", "fanout_limit")).model_copy(
        update={"namespaces": names, "vector": vectors}
    )


def _sources_three_not_current() -> list[SourceCoverage]:
    states: list[SourceState] = ["behind", "not_syncing", "unknown"]
    return [_source(f"source-{i:03d}", states[i] if i < 3 else "current") for i in range(100)]


# The longest rerank leg a knowledge leg carries: a skip with its sentence.
_RERANK_SKIPPED = rerank_leg("builtin:local:jina-v1-turbo", "skipped", "unavailable")


def _search_legs_worst_case() -> Coverage:
    """The bound's case (`SUMMARY_VIEW_MAX_CHARS`): eight legs with their counts and
    timings, the three read per namespace cut by the fan-out limit over 200 namespaces,
    the knowledge leg's reranker skipped, and 100 sources of which 3 are not current."""
    legs = [_fanned_out(name) for name in ("memory", "knowledge", "conversations")]
    legs[1].rerank = _RERANK_SKIPPED
    searched = ("profile", "tracker", "catalog", "live", "live:status-page")
    legs += [_timed(_leg(name)) for name in searched]
    return _block(legs, sources=_sources_three_not_current())


def test_the_summary_view_takes_the_same_cuts_whatever_time_its_legs_took(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bound reads each leg's time at its widest, so a block of legs that ran for
    7 ms and one of legs that ran for 70,000 ms take the same cuts: with the bound at the
    block as it reads it both keep their legs' hits and times, and one character under,
    neither does. Fails when the bound reads the time a leg took: the longer run alone
    then answers bare legs."""
    from server.core import read_envelope

    def block(ms: int) -> Coverage:
        legs = [LegCoverage(leg=name, state="searched", hits=3, ms=ms) for name in ("a", "b")]
        return present_coverage(legs, empty=False, view="summary")

    bound = read_envelope._size(block(7))
    assert bound == read_envelope._size(block(70_000))
    monkeypatch.setattr(read_envelope, "SUMMARY_VIEW_MAX_CHARS", bound)
    assert [[leg.ms for leg in block(ms).legs] for ms in (7, 70_000)] == [[7, 7], [70_000] * 2]
    assert len(json.dumps(block(999_999).model_dump(mode="json"))) == bound
    monkeypatch.setattr(read_envelope, "SUMMARY_VIEW_MAX_CHARS", bound - 1)
    assert [[leg.ms for leg in block(ms).legs] for ms in (7, 70_000)] == [[None] * 2] * 2


@pytest.mark.parametrize("empty", [False, True])
def test_the_summary_view_fits_its_bound(empty: bool) -> None:
    """The summary view of the bound's case holds `SUMMARY_VIEW_MAX_CHARS` while every
    name it leaves out is counted, every leg but a live source searched keeps its state
    and reason, and the knowledge leg its reranker (the ledger and the clients read it
    there); the full view keeps every leg, name, count and timing."""
    cov = _search_legs_worst_case()
    short = finish_coverage(cov, empty=empty, view="summary", vector_method="hnsw")
    assert len(json.dumps(short.model_dump(mode="json"))) <= SUMMARY_VIEW_MAX_CHARS
    # the last cut leaves the skip its reason, without the sentence that words it
    unworded = _RERANK_SKIPPED.model_copy(update={"words": None})
    assert [leg.rerank for leg in short.legs[:3]] == [None, unworded, None]
    assert short.sources_current == 97
    assert short.sources_current + len(short.sources) + (short.sources_more or 0) == 100
    assert [(leg.leg, leg.state, leg.reason) for leg in short.legs] == [
        (leg.leg, leg.state, leg.reason) for leg in cov.legs if leg.leg != "live:status-page"
    ]
    for leg in short.legs[:3]:
        assert len(leg.namespaces or []) + (leg.namespaces_more or 0) == 200
        assert leg.vector is None
    full = finish_coverage(cov, empty=empty, view="full", vector_method="hnsw")
    assert [leg.leg for leg in full.legs] == [leg.leg for leg in cov.legs]
    assert len(full.sources) == 100 and full.sources_current is None
    assert sum(len(leg.namespaces or []) for leg in full.legs) == 600
    assert sum(len(leg.vector or []) for leg in full.legs) == 600
    assert all(leg.hits == 250 and leg.ms == 1500 for leg in full.legs)
    assert full.summary == short.summary


def test_a_leg_cut_to_its_codes_keeps_its_reranker() -> None:
    """Fails when the summary view's cut of each leg to its codes drops the knowledge
    leg's reranker, which the ledger's rerank columns, the CLI's ranking line and the
    dashboard read from the coverage as presented."""
    skipped = [
        VectorLeg(namespace=f"team-{i:02d}", method="hnsw", skipped="building") for i in range(30)
    ]
    leg = _timed(_leg("knowledge")).model_copy(
        update={"vector": skipped, "rerank": _RERANK_SKIPPED}
    )
    short = finish_coverage(_block([leg]), empty=False, view="summary", vector_method="hnsw")
    assert short.legs[0].vector is None and short.legs[0].hits is None  # cut to its codes
    assert short.legs[0].rerank == _RERANK_SKIPPED


def _live_search(cut: int = 0) -> Coverage:
    """A search over 16 live sources with names of 40 characters, the last `cut` of them
    cut at the deadline, beside the indexed legs with their counts and timings."""
    names = [f"live:{f'team-{i:02d}-'.ljust(40, 'w')}" for i in range(16)]
    legs = [_timed(_leg(name)) for name in ("memory", "knowledge", "profile", "conversations")]
    legs.append(_timed(_leg("live", "partial" if cut else "searched")))
    legs += [_timed(_leg(name)) for name in names[: 16 - cut]]
    legs += [_leg(name, "cut_off", "deadline") for name in names[16 - cut :]]
    return _block(legs)


@pytest.mark.parametrize("cut", [0, 3])
def test_the_summary_view_of_sixteen_live_sources_fits_its_bound(cut: int) -> None:
    """Fails when the summary view lists a live source that was searched, or the summary
    names one, which past a few sources keeps the block above `SUMMARY_VIEW_MAX_CHARS`:
    the `live` leg stands for them. A source not searched is still listed and named, and
    the full view lists every source."""
    cov = _live_search(cut)
    short = finish_coverage(cov, empty=False, view="summary")
    assert len(json.dumps(short.model_dump(mode="json"))) <= SUMMARY_VIEW_MAX_CHARS
    missed = [leg.leg for leg in cov.legs if leg.state == "cut_off"]
    assert [leg.leg for leg in short.legs if leg.leg.startswith("live")] == ["live", *missed]
    assert short.summary.startswith(
        "Searched memory, documents, the profile, conversations"
        + ("." if cut else ", live sources.")
    )
    assert short.summary.count(f"{LIVE_LEG_WORDS} team-") == cut
    assert short.complete is not bool(cut)
    full = finish_coverage(cov, empty=False, view="full")
    assert [leg.leg for leg in full.legs] == [leg.leg for leg in cov.legs]
    assert full.summary == short.summary


def test_live_sources_without_the_live_leg_are_each_listed() -> None:
    """A searched live source is folded only into a `live` leg the block holds."""
    cov = _block([_leg("memory"), _leg("live:team-wiki")])
    short = finish_coverage(cov, empty=False, view="summary")
    assert [leg.leg for leg in short.legs] == ["memory", "live:team-wiki"]
    assert short.summary.startswith("Searched memory, live source team-wiki.")


def test_the_summary_view_cuts_end_with_every_name_counted() -> None:
    """With more legs not searched than the bound holds, the cuts still end, keep every
    leg and the summary, and count every name they leave out."""
    cov = _search_legs_worst_case()
    cov.legs[-2:] = [
        _leg("live", "skipped", "not_configured"),
        _leg("live:build-farm", "unavailable", "BACKEND_UNAVAILABLE"),
        _leg("live:status-page", "rate_limited", "breaker_open"),
    ]
    short = finish_coverage(cov, empty=True, view="summary")
    assert len(json.dumps(short.model_dump(mode="json"))) > SUMMARY_VIEW_MAX_CHARS
    assert len(short.legs) == 9
    assert short.summary == finish_coverage(cov, empty=True, view="full").summary
    assert short.sources == [] and short.sources_current == 97 and short.sources_more == 3
    assert all(leg.namespaces is None and leg.namespaces_more == 200 for leg in short.legs[:3])


def test_the_summary_view_drops_the_configured_vector_method() -> None:
    """Entries that used the configured method say nothing, and are left out; a skipped
    or other method stays."""
    vectors = [
        VectorLeg(namespace="a", method="hnsw"),
        VectorLeg(namespace="b", method="exact"),
        VectorLeg(namespace="c", method="hnsw", skipped="building"),
    ]
    cov = _block([_leg("knowledge").model_copy(update={"vector": vectors})])
    short = finish_coverage(cov, empty=False, view="summary", vector_method="hnsw")
    assert [v.namespace for v in short.legs[0].vector or []] == ["b", "c"]
    full = finish_coverage(cov, empty=False, view="full", vector_method="hnsw")
    assert len(full.legs[0].vector or []) == 3


def test_add_leg_replaces_the_same_leg() -> None:
    cov = _block([_leg("memory"), _leg("knowledge")])
    coverage_add_leg(cov, _leg("memory", "cut_off", "deadline"))
    coverage_add_leg(cov, _leg("tracker"))
    assert [(leg.leg, leg.state) for leg in cov.legs] == [
        ("memory", "cut_off"),
        ("knowledge", "searched"),
        ("tracker", "searched"),
    ]


def test_counts_below_one_change_nothing() -> None:
    cov = _block()
    coverage_withhold(cov, "unverified_copy", 0)
    coverage_withhold(cov, "label", -2)
    coverage_trim(cov, "archived", 0)
    assert cov.withheld == {} and cov.trimmed == {}
    coverage_withhold(cov, "label", 2)
    coverage_withhold(cov, "label", 1)
    coverage_trim(cov, "archived", 1)
    assert cov.withheld == {"label": 3} and cov.trimmed == {"archived": 1}


def test_the_past_time_block_dumps_as_it_always_has() -> None:
    """A block of a read of the past dumps exactly its keys, in their order, nulls
    kept: fails when a present-time field leaks into it."""
    block = build_coverage(
        Instants("record", record_bound_ns(K), settled=True),
        namespace="team-a",
        kinds=[kind_coverage("memory")],
        gaps=[Gap(kind="memory", reason="cut")],
        todays=["access"],
        retention_days=None,
    )
    assert block.model_dump(mode="json") == {
        "clock": "record",
        "known_as_of": "2026-03-04T10:00:00Z",
        "record_defaulted": False,
        "as_of": None,
        "namespace": "team-a",
        "complete": False,
        "kinds": [{"kind": "memory", "level": "exact", "retained_from": None, "reason": None}],
        "gaps": [{"kind": "memory", "reason": "cut", "count": None}],
        "todays": ["access"],
        "precision": {
            "record_clock": "server_stamp_ns",
            "tolerance_s": CLOCK_MARGIN_S,
            "settle_s": settle_seconds(),
            "documents_s": 1,
            "settled": True,
        },
        "retention_days": None,
        "valid_basis": None,
        "summary": block.summary,
    }
    assert list(block.model_dump()) == [
        "clock",
        "known_as_of",
        "record_defaulted",
        "as_of",
        "namespace",
        "complete",
        "kinds",
        "gaps",
        "todays",
        "precision",
        "retention_days",
        "valid_basis",
        "summary",
    ]
    assert Coverage.model_validate(block.model_dump()) == block


def test_the_present_time_block_has_no_past_time_key() -> None:
    finished = _finish(_block([_leg("memory")], sources=[_source("wiki")]))
    dumped = finished.model_dump(mode="json")
    assert not PAST_KEYS & set(dumped)
    assert list(dumped) == ["complete", "legs", "sources", "withheld", "trimmed", "summary"]
    assert dumped["legs"] == [{"leg": "memory", "state": "searched"}]
    counted = _block([_leg("memory").model_copy(update={"hits": 0})])
    assert _finish(counted).model_dump(mode="json")["legs"][0]["hits"] == 0
    finished.facet_counts_scope = "page"
    assert "facet_counts_scope" in finished.model_dump()


def test_kind_coverage_still_validates_inside_the_block() -> None:
    """The past-time value types keep their closed lists inside the moved block."""
    with pytest.raises(ValueError, match="kind"):
        Coverage(complete=True, summary="", kinds=[{"kind": "emails", "level": "exact"}])  # type: ignore[list-item]
    assert Coverage(complete=True, summary="", kinds=[KindCoverage(kind="memory", level="none")])


DIGEST = {"org": "acme", "subject": "sa:reader", "acting_party": "", "audience": ""}


def test_the_digest_is_stable_and_binds_every_part() -> None:
    """Fails when reordering or repeating reach pairs changes the digest, when a change
    to any part leaves it unchanged, or when a caller without read claims hashes other
    than the five parts' canonical JSON."""
    reach = [("shop", "viewer"), ("wiki", "writer")]
    base = principal_set_digest(**DIGEST, reach=reach)
    canonical = (
        '{"acting_party":"","audience":"","org":"acme",'
        '"reach":[["shop","viewer"],["wiki","writer"]],"subject":"sa:reader"}'
    )
    assert base == hashlib.sha256(canonical.encode()).hexdigest()[:32]
    assert principal_set_digest(**DIGEST, reach=[*reversed(reach), reach[0]]) == base
    changed = [
        principal_set_digest(**{**DIGEST, part: "other"}, reach=reach)
        for part in ("org", "subject", "acting_party", "audience", "read_claims")
    ]
    changed.append(principal_set_digest(**DIGEST, reach=[("shop", "writer"), ("wiki", "writer")]))
    changed.append(principal_set_digest(**DIGEST, reach=reach[:1]))
    assert base not in changed and len(set(changed)) == len(changed)


def test_a_present_read_with_only_trims_is_complete() -> None:
    """A request option that trims items leaves the block complete; the summary says
    what was trimmed."""
    cov = present_coverage(
        [_leg("memory"), _leg("knowledge")],
        trimmed={"below_floor": 2},
        empty=False,
        view="full",
    )
    assert cov.complete and cov.trimmed == {"below_floor": 2}
    assert ABSENCE_SENTENCE not in cov.summary


def test_a_withheld_copy_makes_the_read_incomplete() -> None:
    cov = present_coverage(
        [_leg("knowledge")], withheld={"unverified_copy": 3}, empty=False, view="full"
    )
    assert not cov.complete and cov.withheld == {"unverified_copy": 3}
    assert cov.summary.endswith(ABSENCE_SENTENCE)


def test_a_source_not_current_makes_the_read_incomplete() -> None:
    behind = SourceCoverage(name="wiki", kind="web", state="behind")
    cov = present_coverage([_leg("knowledge")], sources=[behind], empty=False, view="full")
    assert not cov.complete and cov.sources == [behind]


def test_an_empty_present_read_ends_with_the_absence_sentence() -> None:
    cov = present_coverage([_leg("knowledge")], empty=True, view="summary")
    assert cov.complete and cov.summary.endswith(ABSENCE_SENTENCE)


def test_a_present_read_keeps_its_legs_in_order_and_drops_empty_counts() -> None:
    cov = present_coverage(
        [_leg("memory"), _leg("knowledge", "skipped", "no_query")],
        withheld={"audience": 0},
        trimmed={"below_floor": 0},
        empty=False,
        view="full",
    )
    assert [leg.leg for leg in cov.legs] == ["memory", "knowledge"]
    assert cov.withheld == {} and cov.trimmed == {} and cov.complete
    assert [leg.leg for leg in selected_legs(cov.legs)] == ["memory"]


WIKI_LINK = "https://loom.example.com/settings/connected-accounts?kind=wiki"
TRACKER_LINK = "https://loom.example.com/settings/connected-accounts?kind=tracker"
CONNECT_LEAD = "Connect and present your account to read"
WITHHELD_LEAD = "Withheld until an admin acknowledges what the source exposes"
NOTE_KEYS = {
    "connect_to_read",
    "source_withheld",
    "rechecked",
    "recheck_unavailable",
    "source_notes_more",
}


def _connect(name: str, link: str = WIKI_LINK, namespace: str = "team") -> SourceNote:
    return SourceNote(name=name, namespace=namespace, link=link)


def _withheld(name: str, namespace: str = "team") -> SourceNote:
    return SourceNote(name=name, namespace=namespace)


def _noted(notes: CoverageNotes, *, view: Literal["summary", "full"] = "full") -> Coverage:
    """The finished block of a read whose every leg was searched over current sources,
    with `notes`."""
    return present_coverage(
        [_leg("knowledge")], sources=[_source("wiki")], empty=False, view=view, notes=notes
    )


def test_a_source_to_connect_makes_the_read_incomplete_and_names_it() -> None:
    cov = _noted(CoverageNotes(sources=[("connect_to_read", _connect("Team wiki"))]))
    assert not cov.complete
    assert f"{CONNECT_LEAD}: Team wiki ({WIKI_LINK})." in cov.summary
    assert cov.summary.endswith(ABSENCE_SENTENCE)


def test_a_withheld_source_makes_the_read_incomplete_and_names_it() -> None:
    cov = _noted(CoverageNotes(sources=[("source_withheld", _withheld("Handbook"))]))
    assert not cov.complete
    assert f"{WITHHELD_LEAD}: Handbook." in cov.summary
    assert cov.summary.endswith(ABSENCE_SENTENCE)


def test_the_connect_clause_names_each_link_once_after_its_sources() -> None:
    """Fails when sources of one kind repeat their shared link, or a second kind's
    sources are not grouped under their own."""
    notes = CoverageNotes(
        sources=[
            ("connect_to_read", _connect("Team wiki")),
            ("connect_to_read", _connect("Tracker", TRACKER_LINK)),
            ("connect_to_read", _connect("Design docs")),
        ]
    )
    assert (
        f"{CONNECT_LEAD}: Team wiki, Design docs ({WIKI_LINK}); Tracker ({TRACKER_LINK})."
        in _noted(notes).summary
    )


def test_a_failed_recheck_is_named_and_leaves_the_read_complete() -> None:
    """Fails when a hit served as last synced, which its stored access list admitted,
    makes the answer incomplete, or the summary does not say it was not rechecked."""
    cov = _noted(CoverageNotes(rechecked=3, recheck_unavailable=["ref-1"]))
    assert cov.complete
    assert (cov.rechecked, cov.recheck_unavailable) == (3, ["ref-1"])
    assert recheck_words(1) in cov.summary
    assert recheck_words(1) == (
        "Access to 1 hit could not be rechecked live; it is served as last synced."
    )
    assert recheck_words(3) == (
        "Access to 3 hits could not be rechecked live; they are served as last synced."
    )
    assert ABSENCE_SENTENCE not in cov.summary


def test_the_note_clauses_follow_the_sources_and_precede_the_counts() -> None:
    cov = _block(
        [_leg("knowledge")],
        sources=[_source("wiki", "behind")],
        withheld={"unverified_copy": 2},
        source_withheld=[_withheld("Handbook")],
        connect_to_read=[_connect("Team wiki")],
        recheck_unavailable=["ref-1"],
    )
    assert _finish(cov).summary == (
        "Searched documents. Behind: wiki."
        f" {WITHHELD_LEAD}: Handbook."
        f" {CONNECT_LEAD}: Team wiki ({WIKI_LINK})."
        f" {recheck_words(1)}"
        " Withheld: 2 unverified copies."
        f" {ABSENCE_SENTENCE}"
    )


def test_a_source_noted_twice_is_listed_once_and_sections_merge_in_order() -> None:
    cov = Coverage(complete=True, summary="")
    coverage_note(cov, "connect_to_read", _connect("Team wiki"))
    coverage_note(cov, "connect_to_read", _connect("Team wiki", TRACKER_LINK))
    coverage_note(cov, "connect_to_read", _connect("Team wiki", namespace="other"))
    coverage_note(cov, "source_withheld", _withheld("Team wiki"))
    assert [(n.namespace, n.link) for n in cov.connect_to_read] == [
        ("team", WIKI_LINK),
        ("other", WIKI_LINK),
    ]
    assert cov.source_withheld == [_withheld("Team wiki")]
    merged = Coverage(complete=True, summary="")
    coverage_notes(merged, CoverageNotes(sources=[("source_withheld", _withheld("Handbook"))]))
    coverage_notes(merged, CoverageNotes(sources=[("source_withheld", _withheld("Archive"))]))
    assert [n.name for n in merged.source_withheld] == ["Handbook", "Archive"]


def test_every_producer_on_one_output_reaches_the_block() -> None:
    """Fails when a producer's `add` drops the notes another producer added to the same
    slot, keeps the smaller recheck count, or names a ref twice."""
    slot = CoverageNotes(sources=[("source_withheld", _withheld("Handbook"))])
    slot.add(CoverageNotes(rechecked=3, recheck_unavailable=["ref-1"]))
    slot.add(CoverageNotes(sources=[("connect_to_read", _connect("Team wiki"))]))
    slot.add(CoverageNotes(rechecked=2, recheck_unavailable=["ref-1", "ref-2"]))
    assert (slot.rechecked, slot.recheck_unavailable) == (3, ["ref-1", "ref-2"])
    cov = _noted(slot)
    assert [n.name for n in cov.source_withheld] == ["Handbook"]
    assert [n.name for n in cov.connect_to_read] == ["Team wiki"]
    assert (cov.rechecked, cov.recheck_unavailable) == (3, ["ref-1", "ref-2"])
    assert f"{WITHHELD_LEAD}: Handbook." in cov.summary
    assert f"{CONNECT_LEAD}: Team wiki ({WIKI_LINK})." in cov.summary
    assert recheck_words(2) in cov.summary
    assert not cov.complete


def test_a_block_without_notes_dumps_no_note_key() -> None:
    """Fails when an answer no producer noted serializes otherwise than before the notes
    existed."""
    plain = present_coverage([_leg("knowledge")], empty=False, view="full")
    noted = present_coverage([_leg("knowledge")], empty=False, view="full", notes=CoverageNotes())
    assert not NOTE_KEYS & set(plain.model_dump(mode="json"))
    assert noted.model_dump_json() == plain.model_dump_json()


def _fifty_of_each(refs: int = 0) -> CoverageNotes:
    """50 notes of each source reason, the sources to connect of one kind, and `refs`
    failed rechecks."""
    sources: list[tuple[NoteReason, SourceNote]] = [
        ("connect_to_read", _connect(f"connected source {i:02d}")) for i in range(50)
    ]
    sources += [("source_withheld", _withheld(f"withheld source {i:02d}")) for i in range(50)]
    return CoverageNotes(
        sources=sources,
        rechecked=refs or None,
        recheck_unavailable=[f"ref-{i:024x}" for i in range(refs)],
    )


def test_the_summary_view_cuts_source_notes_to_fit_and_counts_them() -> None:
    """Fails when the summary view leaves more than five notes per reason, does not
    count what it cut, or overruns its bound, or when the full view cuts a note."""
    short = _noted(_fifty_of_each(), view="summary")
    assert len(json.dumps(short.model_dump(mode="json"))) <= SUMMARY_VIEW_MAX_CHARS
    kept = len(short.connect_to_read) + len(short.source_withheld)
    assert len(short.connect_to_read) <= SUMMARY_NAMES_MAX
    assert len(short.source_withheld) <= SUMMARY_NAMES_MAX
    assert kept + (short.source_notes_more or 0) == 100
    assert "and 45 more" in short.summary
    full = _noted(_fifty_of_each())
    assert (len(full.connect_to_read), len(full.source_withheld)) == (50, 50)
    assert full.source_notes_more is None and full.summary == short.summary
    one = _noted(
        CoverageNotes(sources=[("connect_to_read", _connect("Team wiki"))]), view="summary"
    )
    assert one.connect_to_read == [_connect("Team wiki")] and one.source_notes_more is None


def test_no_cut_drops_a_ref_of_a_failed_recheck() -> None:
    """Fails when the summary view, or any of its cuts run to the last, drops a ref of a
    served hit that was not rechecked."""
    notes = _fifty_of_each(refs=10)
    refs = list(notes.recheck_unavailable)
    short = _noted(notes, view="summary")
    assert short.recheck_unavailable == refs
    assert "Access to 10 hits could not be rechecked live" in short.summary
    cut = _noted(notes)
    for step in _FITTING:
        step(cut)
    assert cut.recheck_unavailable == refs
    assert len(cut.connect_to_read) == len(cut.source_withheld) == 1


def test_a_source_note_carries_a_name_and_a_link_and_nothing_else() -> None:
    """Fails when a note can carry a count or an item, or a note without a link dumps
    one."""
    with pytest.raises(ValueError, match="count"):
        SourceNote(name="Handbook", namespace="team", count=1)  # type: ignore[call-arg]
    assert set(SourceNote.model_fields) == {"name", "namespace", "link"}
    assert _withheld("Handbook").model_dump() == {"name": "Handbook", "namespace": "team"}
    cov = _noted(CoverageNotes(sources=[("source_withheld", _withheld("Handbook"))]))
    assert cov.model_dump(mode="json")["source_withheld"] == [
        {"name": "Handbook", "namespace": "team"}
    ]


# A block the audience alone keeps from complete: a leg read partly for it, one skipped
# for it, and the counts withheld for it.
AUDIENCE_ALONE = _block(
    [_leg("memory", "partial", "audience"), _leg("live", "skipped", "audience"), _leg("tracker")],
    withheld={"audience": 2, "label": 1},
)
# Each cause beside the audience that keeps a finished block from complete, as the fields
# it sets on that block.
OTHER_CAUSES: dict[str, dict[str, Any]] = {
    "a leg not searched for its own reason": {
        "legs": [*AUDIENCE_ALONE.legs, _leg("knowledge", "unavailable", "timeout")]
    },
    "a source not current": {"sources": [_source("wiki", "behind")]},
    "a source to connect": {"connect_to_read": [_connect("Wiki")]},
    "a source an admin withheld": {"source_withheld": [_withheld("Handbook")]},
    "a copy withheld for its own reason": {"withheld": {"audience": 2, "stale_copy": 1}},
    "sources the view counted": {"sources_more": 1},
    "source notes the view counted": {"source_notes_more": 1},
    "a past-time gap": {"gaps": [Gap(kind="memory", reason="cut")]},
}


def test_a_block_the_audience_alone_keeps_from_complete_reads_as_the_audiences() -> None:
    """Fails when a block that legs read partly or skipped for the audience and the counts
    withheld for it alone keep from complete does not read as the audience's, or when a
    complete block, or one no audience mark keeps from complete, does."""
    assert incomplete_for_audience_alone(_finish(AUDIENCE_ALONE)) is True
    assert incomplete_for_audience_alone(_finish(_block([_leg("memory")]))) is False
    assert incomplete_for_audience_alone(_finish(_block(), past_complete=False)) is False


@pytest.mark.parametrize("cause", list(OTHER_CAUSES.values()), ids=list(OTHER_CAUSES))
def test_another_cause_beside_the_audience_keeps_a_block_from_reading_as_the_audiences(
    cause: dict[str, Any],
) -> None:
    """Fails when a block that another cause also keeps from complete reads as the
    audience's alone, which leaves that cause out of a narrowed read's summary."""
    finished = _finish(AUDIENCE_ALONE).model_copy(update=cause)
    assert incomplete_for_audience_alone(finished) is False


@pytest.mark.parametrize(
    ("reason", "words"),
    [
        ("timeout", "Rerank skipped: timed out."),
        ("error", "Rerank skipped: the endpoint failed."),
        ("unavailable", "Rerank skipped: the reranker was unavailable."),
        ("too_few", "Rerank skipped: too few candidates."),
        ("not_configured", "Rerank skipped: endpoint not configured."),
        ("order_recent", "Rerank skipped: not used when ordering by date."),
        ("a reason this build has no words for", "Rerank skipped."),
    ],
)
def test_a_skipped_reranker_carries_its_one_sentence(reason: str, words: str) -> None:
    """Fails when a skip's sentence, the one wording every client prints as sent, is not
    built from its reason, or an applied reranker carries a reason or words."""
    assert rerank_leg("fixture", "skipped", reason) == RerankLeg(
        endpoint="fixture", state="skipped", reason=reason, words=words
    )
    assert rerank_leg("fixture", "applied", None).model_dump() == {
        "endpoint": "fixture",
        "state": "applied",
    }
    # Every reason a rerank skips for has its words, and so does a search ordered by date.
    assert set(RERANK_SKIP_WORDS) == {*get_args(RerankSkip), "order_recent"}
    assert RERANK_CALL_SKIPS == {"timeout", "error"}
