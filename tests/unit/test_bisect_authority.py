"""The pure half of cause ranking: which pull requests an issue's `caused_by` link ends
name and at what authority, where a lead lands in a ranked pool, and what the verdict
counts. A defect these fail on: an end of another repository or of no pull request
counted, a repository spelled otherwise than the tracker's refs, a lead outranking the strong link of a second asserter, a lead placed above a
scan hit it ties, a lead moved below a neighbour the pool's order ranks apart (a demoted
one, one with a lesser symbol bonus, one a promotion or the rerank placed), a lead given
a score, a lead the scan did not reach appended while open, merged at no known time or
merged after the report, or counted as a hit."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from server.code.domain.index.blame_introduced import Mark
from server.tracker.domain import bisect as bi

APP = "acme/app"
PR = "https://code.example.com/acme/app/pull/{}"
MERGED = datetime(2026, 3, 1, tzinfo=UTC)


def _hit(n: int, score: float, *, why: list[str] | None = None, **over: Any) -> bi.Candidate:
    return bi.Candidate(
        pr_number=n,
        title=f"change {n}",
        author="ada",
        merged_at="2026-04-01T00:00:00",
        minor_version="26.4",
        score=score,
        why=list(why or []),
        **over,
    )


def _row(n: int, *, merged: datetime | None = MERGED) -> dict[str, Any]:
    """PR `n`'s tracker row: merged at `merged`, or open with None."""
    return {
        "number": n,
        "is_pr": 1,
        "is_merged": int(merged is not None),
        "closed_at": merged,
        "title": f"Change {n}",
        "author": "bo",
        "url": PR.format(n),
    }


def test_an_end_names_a_pull_request_of_one_of_the_trackers_repositories() -> None:
    got = bi.cause_numbers(
        [
            (PR.format(77), "lead"),
            ("https://code.example.com/Acme/App/pulls/78/", "strong"),
            ("https://code.example.com/acme/other/pull/79", "strong"),
            ("https://code.example.com/acme/app/issues/80", "strong"),
            ("https://code.example.com/acme/app/pull/81/files", "strong"),
            ("ftp://code.example.com/acme/app/pull/82", "strong"),
            ("entity:service/app", "strong"),
            ("https://[code.example.com/acme/app/pull/83", "strong"),
        ],
        [APP],
    )
    assert got == {(APP, 77): "lead", (APP, 78): "strong"}
    # The repository as the tracker names it, which its `repo#number` refs spell
    assert bi.cause_numbers([(PR.format(77), "strong")], ["Acme/App"]) == {
        ("Acme/App", 77): "strong"
    }


def test_the_strongest_authority_of_a_pull_request_wins_in_first_seen_order() -> None:
    links = [
        (PR.format(5), "strong"),
        (PR.format(77), "lead"),
        ("https://code.example.com/acme/app/pulls/77", "strong"),
        (PR.format(5), "lead"),
        ("https://code.example.com/acme/docs/pull/77", "lead"),  # another repository's 77
    ]
    assert list(bi.cause_numbers(links, [APP, "acme/docs"]).items()) == [
        ((APP, 5), "strong"),
        ((APP, 77), "strong"),
        (("acme/docs", 77), "lead"),
    ]


def test_a_lead_sits_below_a_hit_it_ties_and_keeps_its_score() -> None:
    pool = [_hit(1, 2.0), _hit(77, 1.25, why=["vector"]), _hit(2, 1.25), _hit(3, 1.0)]

    out = bi.place_lead_causes(pool, [77, 99], {77: _row(77), 99: _row(99)}, report_at=None)

    assert [(c.pr_number, c.score) for c in out] == [
        (1, 2.0),
        (2, 1.25),
        (77, 1.25),
        (3, 1.0),
        (99, 0.0),
    ]
    lead = out[2]
    assert lead.named_by == bi.LEAD_NAMED and lead.why == ["caused_by_lead", "vector"]
    appended = out[-1]
    assert appended.named_by == bi.LEAD_NAMED and appended.why == ["caused_by_lead"]
    assert appended.as_dict()["named_by"] == "caused_by_lead" and appended.title == "Change 99"
    assert appended.merged_at == "2026-03-01T00:00:00+00:00"
    assert appended.lead_only and not lead.lead_only
    assert all(c.named_by == "" for c in out if c.pr_number in (1, 2, 3))


def _placed(pool: list[bi.Candidate], leads: list[int], **kw: Any) -> list[int]:
    return [c.pr_number for c in bi.place_lead_causes(pool, leads, {}, report_at=None, **kw)]


def test_a_lead_ties_only_the_neighbours_the_pools_order_ranks_alike() -> None:
    """The marked order ranks a hard-demoted candidate last and adds the symbol bonus to
    the score (`rank_marked`): a lead above a demoted neighbour, or above one of the same
    score with a lesser bonus, stays, and a lead ties a neighbour of its own tier and
    score with the bonus. A lead a promotion or the rerank placed stays too."""
    backport = Mark(demoted="backport")
    assert _placed([_hit(77, 1.0), _hit(9, 1.0, mark=backport)], [77]) == [77, 9]
    pool = [
        _hit(77, 1.0, mark=Mark(touches_symbol="true")),
        _hit(76, 1.0),
        _hit(8, 1.0),
        _hit(9, 1.0, mark=backport),
        _hit(75, 1.0, mark=Mark(demoted="revert")),
    ]
    assert _placed(pool, [77, 76, 9]) == [77, 8, 76, 75, 9]
    pool = [
        _hit(77, 1.0, mark=Mark(touches_symbol="named")),
        _hit(8, 0.75, mark=Mark(touches_symbol="true")),
    ]
    assert _placed(pool, [77]) == [8, 77]
    for placed in (
        {"blamed_by_fix": {"fix_pr": 5}},
        {"named_cause_by": [{"pr_number": 5, "title": "Fix it"}]},
        {"why": ["llm_rerank"]},
    ):
        assert _placed([_hit(77, 1.0, **placed), _hit(8, 1.0)], [77]) == [77, 8], placed


def test_a_fused_pool_ranks_by_the_fused_score_alone() -> None:
    """The fusion's order ignores the symbol bonus: a fused score above another is no
    tie with it whatever their bonuses add up to."""
    pool = [_hit(77, 0.75), _hit(8, 0.5, mark=Mark(touches_symbol="named"))]

    assert _placed(pool, [77], fused=True) == [77, 8]
    assert _placed(pool, [77]) == [8, 77]  # unfused, the bonus makes them equal


def test_a_rescanned_pool_marks_the_strong_causes_in_place() -> None:
    pool = [_hit(8, 1.5), _hit(77, 1.0), _hit(9, 1.0)]

    bi.mark_strong_causes(pool, [77, 99])

    assert [(c.pr_number, c.score, c.named_by) for c in pool] == [
        (8, 1.5, ""),
        (77, 1.0, "caused_by_edge"),
        (9, 1.0, ""),
    ]


def test_a_lead_above_a_lower_score_stays_and_an_unknown_lead_is_not_appended() -> None:
    pool = [_hit(77, 1.25), _hit(3, 1.0)]

    out = bi.place_lead_causes(pool, [77, 98], {77: _row(77)}, report_at=None)

    assert [c.pr_number for c in out] == [77, 3] and out[0].score == 1.25


def test_an_unscanned_lead_is_appended_only_when_merged_no_later_than_the_report() -> None:
    """The scan holds its candidates to merged pull requests no later than the report:
    a lead it did not reach is held to the same."""
    rows = {
        90: _row(90),
        91: _row(91, merged=datetime(2026, 3, 20, tzinfo=UTC)),  # after the report
        92: _row(92, merged=None),  # open: no merge time to bound a mirror search
        93: {**_row(93), "closed_at": None},  # merged at no known time
        94: {**_row(94), "is_merged": 0},  # closed unmerged
    }

    out = bi.place_lead_causes(
        [_hit(1, 1.0)], [90, 91, 92, 93, 94], rows, report_at=datetime(2026, 3, 10, tzinfo=UTC)
    )

    assert [(c.pr_number, c.score) for c in out] == [(1, 1.0), (90, 0.0)]
    # with no report time, the merged ones with a known time are kept
    out = bi.place_lead_causes([], [91, 92, 93, 94], rows, report_at=None)
    assert [c.pr_number for c in out] == [91]


def test_a_lead_the_scan_did_not_reach_is_no_hit_for_the_verdict() -> None:
    lead = bi.lead_candidate(_row(77), 77)
    searched = {
        "versions": ["26.3"],
        "paths": ["src/a.cpp"],
        "introduced_commit": "",
        "qa_ok": True,
    }

    assert bi.verdict_of(candidates=[lead], **searched) == (bi.NO_CANDIDATES, [])
    assert bi.verdict_of(candidates=[_hit(9, 0.5), lead], **searched) == (bi.CANDIDATES, [])


def test_a_strong_link_names_its_pull_requests_above_any_hit() -> None:
    (named,) = bi.graph_candidates({77: _row(77)}, [77])
    assert (named.pr_number, named.score, named.named_by) == (77, 3.0, "caused_by_edge")
    assert named.url == PR.format(77) and named.why == []
