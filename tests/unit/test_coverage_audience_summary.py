"""The coverage of a read cut to an audience: a leg partly read or skipped for the
audience is named in no clause of the summary, yet keeps the answer incomplete; a leg
searched whole reads partly searched once the request lost a namespace to its
audience, unless its reads counted what the audience cut from it; and that count keeps
the answer incomplete while the summary never states it."""

from __future__ import annotations

import pytest

from server.auth import reach
from server.auth.jwt import AuthInfo
from server.code.app import repo_scope
from server.code.domain.index.repos import RegistryUnread
from server.core.read_envelope import (
    ABSENCE_SENTENCE,
    LegCoverage,
    SourceCoverage,
    WithheldReason,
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


@pytest.mark.parametrize(
    ("reason", "words"),
    [("audience", "not readable by the audience"), ("label", "labelled for other readers")],
)
def test_a_narrowed_summary_gives_no_count_of_what_the_audience_withheld(
    reason: WithheldReason, words: str
) -> None:
    """The count stays in `withheld` and keeps the answer incomplete; the summary keeps
    the other counts and the sources the audience reads, and states it only outside a
    narrowed read: the candidates the audience cut, and the rows it withheld for their
    label."""
    legs = [LegCoverage(leg="knowledge", state="searched", hits=2)]
    behind = [SourceCoverage(name="Wiki", kind="gdrive", state="behind")]
    withheld: dict[WithheldReason, int] = {reason: 3, "stale_copy": 2}
    cov = present_coverage(
        legs, sources=behind, withheld=withheld, empty=False, view="full", narrowed=True
    )
    assert cov.complete is False and cov.withheld == withheld
    assert [leg.state for leg in cov.legs] == ["searched"]
    assert "3" not in cov.summary and words not in cov.summary
    assert "2 stale copies" in cov.summary and "Wiki" in cov.summary
    assert cov.summary.endswith(ABSENCE_SENTENCE)
    named = present_coverage(legs, withheld=withheld, empty=False, view="full")
    assert f"3 {words}" in named.summary


def test_an_audience_that_cost_no_candidate_leaves_the_answer_complete() -> None:
    legs = [LegCoverage(leg="knowledge", state="searched", hits=2)]
    cov = present_coverage(legs, withheld={}, empty=False, view="full", narrowed=True)
    assert cov.complete is True


@pytest.mark.parametrize("cut", [True, False])
def test_a_section_that_counted_what_the_audience_cost_it_reads_searched_unless_part_was_lost(
    cut: bool,
) -> None:
    """A section that counted is marked when part of what the audience cost it went
    uncounted, whether or not the request lost a namespace; one that counted nothing is
    marked when the request lost one."""

    def section(name: str, lost: bool | None) -> SectionResult:
        leg = LegCoverage(leg=name, state="searched")
        return SectionResult(name, None, leg, withheld={"audience": 1}, audience_lost=lost)

    results = [section("knowledge", False), section("memory", True), section("tracker", None)]
    cov = fanout._coverage(results, {}, {}, cut=cut)
    assert [(leg.leg, leg.state, leg.reason) for leg in cov.legs] == [
        ("knowledge", "searched", None),
        ("memory", "partial", "audience"),
        ("tracker", "partial" if cut else "searched", "audience" if cut else None),
    ]
    assert cov.withheld == {"audience": 3}


@pytest.mark.parametrize(
    ("scope", "trunk", "cut"),
    [
        (("acme", "code-app"), "code-app", True),
        (("acme", "code-app"), "", False),  # not a repository index
        (("acme", "code-app"), "code-lib", False),  # refused by the caller's own grants
        (("acme", "code-app"), RegistryUnread("unread"), False),
        (("other", "code-app"), "code-app", False),  # a scope of another org
        (None, "code-app", False),
    ],
)
def test_only_a_repository_the_audience_cut_reads_as_cut(
    monkeypatch: pytest.MonkeyPatch,
    scope: tuple[str, str] | None,
    trunk: str | Exception,
    cut: bool,
) -> None:
    """The legs count no repository document or decision, so a repository the audience
    cut marks them all; one the plan could not read for another reason does not."""

    def trunk_of(org: str, code_namespace: str) -> str:
        if isinstance(trunk, Exception):
            raise trunk
        return trunk

    monkeypatch.setattr(repo_scope, "current_code_scope", lambda: scope)
    monkeypatch.setattr(repo_scope, "trunk_namespace_of", trunk_of)
    monkeypatch.setattr(repo_scope.reach, "withheld_namespaces", lambda: frozenset({"code-app"}))
    assert repo_scope.repo_cut_in_scope("acme") is cut


@pytest.mark.parametrize(("repo_namespace", "cut"), [("", True), ("code-app", False)])
async def test_the_plan_records_the_repository_cut_when_it_reads_none(
    monkeypatch: pytest.MonkeyPatch, repo_namespace: str, cut: bool
) -> None:
    """A plan that reads the repository was never cut from it."""
    from server.memory.app.loom_search import plan as plan_module
    from tests.unit._search_plan import search_plan

    monkeypatch.setattr(plan_module, "repo_cut_in_scope", lambda org: True)
    built = await search_plan(
        org="acme",
        namespace="k",
        query="renewal",
        namespace_scope="this",
        repo_namespace=repo_namespace,
        sections=["memory"],
    )
    assert built.repo_cut is cut


@pytest.mark.parametrize("uncounted", [False, True])
def test_a_pack_keeps_its_knowledge_leg_searched_when_its_reads_counted(
    monkeypatch: pytest.MonkeyPatch, uncounted: bool
) -> None:
    """The pack's knowledge reads count what the audience cut from them; its other
    sections count nothing and read partly searched for the audience."""
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app import context_pack

    monkeypatch.setattr(context_pack.reach, "audience_cut", lambda: True)
    monkeypatch.setattr(context_pack.reach, "narrowed", lambda: True)
    input = ContextPackInput(
        org="acme", namespace="k", agent="a", query="renewal", include_knowledge=True
    )
    st = context_pack._PackState(input, dict(context_pack._DEFAULT_SECTION_TOKENS[input.mode]))
    st.sources = []
    st.tally.withheld["audience"] = {("s", "doc/1")}
    st.tally.uncounted = uncounted
    cov = context_pack._pack_coverage(st, empty=False)
    states = {leg.leg: (leg.state, leg.reason) for leg in cov.legs}
    assert states["knowledge"] == (("partial", "audience") if uncounted else ("searched", None))
    others = [
        state
        for name, state in states.items()
        if name != "knowledge" and state[0] in ("searched", "partial")
    ]
    assert others and all(state == ("partial", "audience") for state in others)
    assert cov.withheld == {"audience": 1} and cov.complete is False
    assert "1" not in cov.summary


def test_a_namespace_withheld_for_its_label_is_counted_and_an_audience_cut_is_not() -> None:
    """A namespace cut because the audience does not read its default label's namespaces
    counts under `withheld.labelled_namespace`, apart from a section's rows under
    `withheld.label`; one the audience alone does not read only marks the legs."""
    leg = LegCoverage(leg="memory", state="searched")
    results = [SectionResult("memory", None, leg, withheld={"label": 2})]
    group = reach.Reach(org="acme", audience=reach.Audience("group", "g", "group:g"))
    with reach.bound(group):
        reach.note_withheld("team", "labelled_namespace")
        reach.note_withheld("col-k")
        counted = reach.withheld_counts()
        cov = fanout._coverage(results, {}, {}, cut=reach.audience_cut(), withheld=counted)
    assert counted == {"labelled_namespace": 1}
    assert cov.withheld == {"labelled_namespace": 1, "label": 2}
    assert [(leg.state, leg.reason) for leg in cov.legs] == [("partial", "audience")]
    shown = present_coverage(cov.legs, withheld=cov.withheld, empty=False, view="full")
    counts = "2 labelled for other readers, 1 namespace labelled for other readers"
    assert shown.complete is False and counts in shown.summary
