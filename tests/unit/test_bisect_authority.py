"""The pure half of cause ranking: which pull request numbers an issue's `caused_by` link
ends name and at what authority, where a lead lands in a ranked pool, and what the
verdict counts. A defect these fail on: an end of another repository or of no pull
request counted, a lead outranking the strong link of a second asserter, a lead placed
above a scan hit it ties, a lead given a score, a lead the scan did not reach appended
while open, merged at no known time or merged after the report, or counted as a hit."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from server.tracker.domain import bisect as bi

APP = "acme/app"
PR = "https://code.example.com/acme/app/pull/{}"
MERGED = datetime(2026, 3, 1, tzinfo=UTC)


def _hit(n: int, score: float, *, why: list[str] | None = None) -> bi.Candidate:
    return bi.Candidate(
        pr_number=n,
        title=f"change {n}",
        author="ada",
        merged_at="2026-04-01T00:00:00",
        minor_version="26.4",
        score=score,
        why=list(why or []),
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
    assert got == {77: "lead", 78: "strong"}


def test_the_strongest_authority_of_a_number_wins_in_first_seen_order() -> None:
    links = [
        (PR.format(5), "strong"),
        (PR.format(77), "lead"),
        ("https://code.example.com/acme/app/pulls/77", "strong"),
        (PR.format(5), "lead"),
    ]
    assert list(bi.cause_numbers(links, [APP]).items()) == [(5, "strong"), (77, "strong")]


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
