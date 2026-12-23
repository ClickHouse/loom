"""The pure half of cause ranking: which pull request numbers an issue's `caused_by` link
ends name and at what authority, and where a lead lands in a ranked pool. A defect these
fail on: an end of another repository or of no pull request counted, a lead outranking
the strong link of a second asserter, a lead placed above a scan hit it ties, or a lead
given a score."""

from __future__ import annotations

from typing import Any

from server.tracker.domain import bisect as bi

APP = "acme/app"
PR = "https://code.example.com/acme/app/pull/{}"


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


def _row(n: int) -> dict[str, Any]:
    return {"number": n, "is_pr": 1, "title": f"Change {n}", "author": "bo", "url": PR.format(n)}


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

    out = bi.place_lead_causes(pool, [77, 99], {77: _row(77), 99: _row(99)})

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
    assert all(c.named_by == "" for c in out if c.pr_number in (1, 2, 3))


def test_a_lead_above_a_lower_score_stays_and_an_unknown_lead_is_not_appended() -> None:
    pool = [_hit(77, 1.25), _hit(3, 1.0)]

    out = bi.place_lead_causes(pool, [77, 98], {77: _row(77)})

    assert [c.pr_number for c in out] == [77, 3] and out[0].score == 1.25


def test_a_strong_link_names_its_pull_requests_above_any_hit() -> None:
    (named,) = bi.graph_candidates({77: _row(77)}, [77])
    assert (named.pr_number, named.score, named.named_by) == (77, 3.0, "caused_by_edge")
    assert named.url == PR.format(77) and named.why == []
