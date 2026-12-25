"""The coverage of a read cut to an audience: a leg partly read or skipped for the
audience is named in no clause of the summary, yet keeps the answer incomplete; a leg
searched whole reads partly searched once the request lost a namespace to its
audience."""

from __future__ import annotations

import pytest

from server.auth import reach
from server.auth.jwt import AuthInfo
from server.core.read_envelope import (
    ABSENCE_SENTENCE,
    LegCoverage,
    SourceCoverage,
    audience_marked,
    present_coverage,
)
from server.knowledge.app import coverage_sources, source_access
from server.memory.app.loom_search import fanout
from server.memory.app.loom_search.sections import SectionResult
from server.operations.base import Role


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


def _listed(source_id: str, name: str, *, shown_to_all: bool) -> coverage_sources._Listed:
    return coverage_sources._Listed(
        source_id=source_id,
        shown_to_all=shown_to_all,
        name=name,
        kind="gdrive",
        state="behind",
        last_synced_at=None,
        lag_bound_s=None,
    )


async def test_a_source_outside_what_the_audience_reads_is_not_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request cut to an audience reads no mirror (`source_access.prepare` binds the
    plain plan), so of the namespace the audience reads only the source shown to every
    reader is listed: a mirrored one is read for one reader, never for an audience. A
    namespace the gate withheld is never asked."""
    judged = {
        "k": (
            _listed("wiki", "Wiki", shown_to_all=True),
            _listed("inbox", "Inbox", shown_to_all=False),
        ),
        "s": (_listed("secret", "Secret", shown_to_all=True),),
    }

    async def _judged(org: str, namespaces: list[str]) -> dict[str, tuple[object, ...]]:
        return {ns: judged[ns] for ns in namespaces}

    ana = AuthInfo(
        subject="ana@example.com",
        org="acme",
        namespaces=("*",),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    monkeypatch.setattr(coverage_sources, "_judged", _judged)
    monkeypatch.setattr(source_access, "current_auth", lambda: ana)
    group = reach.Reach(org="acme", audience=reach.Audience("group", "g", "group:g"))
    with reach.bound(group):
        plan = await source_access.prepare("acme", ["k"])
    assert plan.searched_sources == {}
    listed = await coverage_sources.coverage_sources("acme", ["k"], mirrors=plan.searched_sources)
    assert not isinstance(listed, coverage_sources.SourcesUnread)
    assert [s.name for s in listed] == ["Wiki"]
    cov = present_coverage(
        [LegCoverage(leg="knowledge", state="partial", reason="audience", hits=1)],
        sources=listed,
        empty=False,
        view="full",
        narrowed=True,
    )
    assert "Wiki" in cov.summary
    assert "Inbox" not in cov.summary and "Secret" not in cov.summary
    searched = await coverage_sources.coverage_sources(
        "acme", ["k"], mirrors={("mirror-k", "inbox"): "k"}
    )
    assert not isinstance(searched, coverage_sources.SourcesUnread)
    assert sorted(s.name for s in searched) == ["Inbox", "Wiki"], "a searched mirror is listed"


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


def test_a_namespace_withheld_for_its_label_is_counted_and_an_audience_cut_is_not() -> None:
    """A namespace cut because the audience does not read its default label's namespaces
    counts under `withheld.label`; one the audience alone does not read only marks the
    legs."""
    results = [SectionResult("memory", None, LegCoverage(leg="memory", state="searched"))]
    group = reach.Reach(org="acme", audience=reach.Audience("group", "g", "group:g"))
    with reach.bound(group):
        reach.note_withheld("team", "label")
        reach.note_withheld("col-k")
        counted = reach.withheld_counts()
        cov = fanout._coverage(results, {}, {}, cut=reach.audience_cut(), withheld=counted)
    assert counted == {"label": 1} and cov.withheld == {"label": 1}
    assert [(leg.state, leg.reason) for leg in cov.legs] == [("partial", "audience")]
    shown = present_coverage(cov.legs, withheld=counted, empty=False, view="full")
    assert shown.complete is False and "1 labelled for other readers" in shown.summary
