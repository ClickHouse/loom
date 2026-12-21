"""The coverage of a read cut to an audience: a leg partly read or skipped for the
audience is named in no clause of the summary, yet keeps the answer incomplete; a leg
searched whole reads partly searched once the request lost a namespace to its
audience."""

from __future__ import annotations

from server.core.read_envelope import (
    ABSENCE_SENTENCE,
    LegCoverage,
    SourceCoverage,
    audience_marked,
    present_coverage,
)
from server.memory.app.loom_search import fanout
from server.memory.app.loom_search.sections import SectionResult


def test_a_leg_cut_for_the_audience_is_named_in_no_clause() -> None:
    legs = [
        LegCoverage(leg="memory", state="searched", hits=2),
        LegCoverage(leg="knowledge", state="partial", reason="audience", hits=1),
        LegCoverage(leg="live", state="skipped", reason="audience"),
    ]
    cov = present_coverage(legs, empty=False, view="full", narrowed=True)
    assert cov.complete is False
    assert cov.summary.endswith(ABSENCE_SENTENCE)
    assert "documents" not in cov.summary and "live sources" not in cov.summary
    assert "audience" not in cov.summary
    named = present_coverage(legs, empty=False, view="full")
    assert "audience" in named.summary, "outside a narrowed read the leg is named"


def test_a_behind_source_the_audience_reads_stays_listed() -> None:
    cov = present_coverage(
        [LegCoverage(leg="knowledge", state="searched", hits=1)],
        sources=[SourceCoverage(name="Wiki", kind="gdrive", state="behind")],
        empty=False,
        view="full",
        narrowed=True,
    )
    assert "Wiki" in cov.summary


def test_the_marker_falls_on_every_leg_searched_whole() -> None:
    searched = LegCoverage(leg="memory", state="searched", hits=3)
    marked = audience_marked(searched, True)
    assert (marked.state, marked.reason, marked.hits) == ("partial", "audience", 3)
    assert searched.state == "searched", "the leg it was given is not changed"
    assert audience_marked(searched, False) is searched
    skipped = LegCoverage(leg="tracker", state="skipped", reason="filtered_out")
    assert audience_marked(skipped, True) is skipped


def test_a_fan_out_that_lost_a_namespace_reads_no_leg_whole() -> None:
    results = [
        SectionResult("memory", None, LegCoverage(leg="memory", state="searched")),
        SectionResult(
            "live",
            None,
            LegCoverage(leg="live", state="searched"),
            legs=[LegCoverage(leg="live:wiki", state="searched")],
        ),
        SectionResult("tracker", None, LegCoverage(leg="tracker", state="skipped", reason="kind")),
    ]
    cut = fanout._coverage(results, {}, {}, cut=True)
    assert [(leg.leg, leg.state, leg.reason) for leg in cut.legs] == [
        ("memory", "partial", "audience"),
        ("live", "partial", "audience"),
        ("live:wiki", "partial", "audience"),
        ("tracker", "skipped", "kind"),
    ]
    whole = fanout._coverage(results, {}, {})
    assert [leg.state for leg in whole.legs] == ["searched", "searched", "searched", "skipped"]
