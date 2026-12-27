"""`build_plan` settles what a `search.query` request reads before any section starts:
the fan-out with its fallback, the tracker preparation and which sections run, capture
consent over every namespace read, and the knowledge scope, whose failure is kept for
its section while a refused link filter or facet answers the call.

The plan's reads are stood in; each test records what they were asked.
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError, ScopeTooLargeError, ValidationError
from server.knowledge.app import repo_docs
from server.memory.api.models_loom_search import SearchInput
from server.memory.app.loom_search import plan as loom_plan
from server.memory.app.loom_search.tracker_leg import TrackerSearchPlan
from server.observability import degradations

ORG = "acme"
HOME = "home"
_TRACKER = TrackerSearchPlan(ORG, ("tracker-a",), deadline=math.inf, namespace_limit=1)


@dataclass
class _Asked:
    """What the plan's reads answer, and what they were asked."""

    tracker: TrackerSearchPlan | BaseException | None = None
    narrowed: bool = False
    fanout_error: Exception | None = None
    repo_namespace: str = ""
    trackers: int = 0
    knowledge: list[Any] = field(default_factory=list)
    consent: list[tuple[str, list[str]]] = field(default_factory=list)


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> _Asked:
    from server.auth import fanout as auth_fanout
    from server.knowledge.app.source_access import ReadPlan
    from server.observability import capture_consent

    got = _Asked()

    async def namespaces(org: str, namespace: str, scope: str) -> tuple[list[str], list[str]]:
        if got.fanout_error is not None:
            raise got.fanout_error
        return ([namespace, "team-x"], ["team-y"]) if scope == "all_mine" else ([namespace], [])

    async def repository(_org: str) -> str:
        return got.repo_namespace

    async def tracker(*_args: Any, **_kwargs: Any) -> TrackerSearchPlan | None:
        got.trackers += 1
        if isinstance(got.tracker, BaseException):
            raise got.tracker
        return got.tracker

    async def narrow_to(org: str, namespaces: list[str]) -> None:
        got.consent.append((org, list(namespaces)))

    async def knowledge(
        input: Any, repo_namespace: str, _scope: Any = None
    ) -> tuple[str, ReadPlan]:
        # Recorded with the consent narrowed before it, which the scope must follow.
        got.knowledge.append((input.namespace_scope, repo_namespace, len(got.consent)))
        return "scope", ReadPlan(input.org)

    monkeypatch.setattr(auth_fanout, "namespaces_to_search", namespaces)
    monkeypatch.setattr(loom_plan, "repo_namespace_in_scope", repository)
    monkeypatch.setattr(loom_plan, "prepare_tracker_search", tracker)
    monkeypatch.setattr(loom_plan, "request_scope", lambda: SimpleNamespace(narrowed=got.narrowed))
    monkeypatch.setattr(capture_consent, "narrow_to", narrow_to)
    monkeypatch.setattr(loom_plan, "_prepare_knowledge", knowledge)
    return got


def _input(**fields: Any) -> SearchInput:
    return SearchInput(org=ORG, namespace=HOME, query="deploy day", **fields)


async def test_the_fanout_and_its_unread_names_come_from_one_read(asked: _Asked) -> None:
    """Fails when the plan reads other namespaces than the fan-out gives, loses the
    names it left unread, or narrows consent over fewer namespaces than it reads."""
    asked.repo_namespace = "repo"
    plan = await loom_plan.build_plan(_input())
    assert (plan.namespace_scope, plan.namespaces, plan.namespaces_skipped) == (
        "all_mine",
        (HOME, "team-x"),
        ("team-y",),
    )
    assert plan.repo_namespace == "repo"
    assert asked.consent == [(ORG, [HOME, "team-x", "repo"])]


async def test_an_unresolved_fanout_narrows_to_the_addressed_namespace(
    asked: _Asked,
) -> None:
    """Fails when a fan-out that cannot be resolved widens the search, fails it, or
    leaves `degraded` silent about the narrowing."""
    asked.fanout_error = RuntimeError("the grants read failed")
    degradations.begin()
    plan = await loom_plan.build_plan(_input())
    assert (plan.namespace_scope, plan.namespaces, plan.namespaces_skipped) == ("this", (HOME,), ())
    assert asked.consent == [(ORG, [HOME])]
    assert any("namespaces_unresolved" in note for note in degradations.current())
    # The knowledge scope follows the narrowing.
    assert asked.knowledge == [("this", "", 1)]


async def test_a_caller_with_no_tracker_namespace_has_no_tracker_section(
    asked: _Asked,
) -> None:
    """Fails when the tracker corpus is listed to a caller who reads no tracker
    namespace, so the answer names a leg that does not exist for them."""
    plan = await loom_plan.build_plan(_input())
    assert asked.trackers == 1
    assert plan.sections == {"memory", "knowledge", "profile", "conversations", "catalog"}
    assert plan.tracker is None


async def test_the_catalogue_is_a_first_page_section_a_request_or_the_deployment_leaves_out(
    asked: _Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a first page that names no sections misses the catalogue, when a later
    page or a request that leaves it out of `sections` plans it, or when
    `mcp_loom_search_catalog_enabled` off still plans it unasked: a request that names it
    then plans it, and its section answers it skipped as not configured."""
    from server.knowledge.app import catalog_section
    from server.settings import settings

    async def sections(**fields: Any) -> frozenset[str]:
        return (await loom_plan.build_plan(_input(**fields))).sections

    assert "catalog" in await sections()
    assert await sections(sections=["catalog"]) == {"catalog"}
    assert "catalog" not in await sections(sections=["memory", "knowledge"])
    assert "catalog" not in await sections(page="p_next")
    assert await sections(sections=["catalog", "memory"], page="p_next") == {"memory"}
    monkeypatch.setattr(settings, "mcp_loom_search_catalog_enabled", False)
    assert "catalog" not in await sections()
    named = await loom_plan.build_plan(_input(sections=["catalog"]))
    assert named.sections == {"catalog"}
    leg = catalog_section.CatalogSection().applies(named)
    assert leg is not None and (leg.state, leg.reason) == ("skipped", "not_configured")


async def test_a_request_without_the_tracker_section_prepares_no_tracker_search(
    asked: _Asked,
) -> None:
    """Fails when a request that leaves the tracker out still runs its discovery, whose
    time comes out of the sections' deadline and whose namespaces narrow consent."""
    asked.tracker = _TRACKER
    plan = await loom_plan.build_plan(_input(sections=["memory"]))
    assert asked.trackers == 0
    assert plan.sections == {"memory"} and plan.tracker is None
    assert asked.consent == [(ORG, [HOME, "team-x"])]
    assert asked.knowledge == []


async def test_a_prepared_tracker_shares_consent_and_a_failed_one_is_kept(
    asked: _Asked,
) -> None:
    """Fails when the tracker's namespaces escape the consent the other sections read
    under, another org's are narrowed under the caller's org, or a failed preparation
    is dropped instead of kept for the tracker section to report."""
    asked.tracker = _TRACKER
    plan = await loom_plan.build_plan(_input(namespace_scope="this"))
    assert plan.tracker is _TRACKER and "tracker" in plan.sections
    assert asked.consent == [(ORG, [HOME, "tracker-a"])]

    asked.consent.clear()
    asked.tracker = TrackerSearchPlan("other-org", ("tracker-b",), math.inf, 1)
    await loom_plan.build_plan(_input(namespace_scope="this"))
    assert asked.consent == [(ORG, [HOME]), ("other-org", ["tracker-b"])]

    asked.tracker = TimeoutError()
    plan = await loom_plan.build_plan(_input(namespace_scope="this"))
    assert plan.tracker is asked.tracker and "tracker" in plan.sections


@pytest.mark.parametrize("why", ["reviewed_only", "narrowed"])
async def test_a_read_the_tracker_cannot_answer_lists_it_unprepared(
    asked: _Asked, why: str
) -> None:
    """Fails when `reviewed_only` or a token scoped below the namespace runs the
    tracker discovery, or drops the section that reports itself skipped."""
    asked.tracker = _TRACKER
    asked.narrowed = why == "narrowed"
    plan = await loom_plan.build_plan(_input(reviewed_only=why == "reviewed_only"))
    assert asked.trackers == 0
    assert "tracker" in plan.sections and plan.tracker is None
    assert plan.narrowed is asked.narrowed


@pytest.mark.parametrize(
    ("fields", "live"),
    [
        ({"live": True}, True),
        ({"live": False}, False),
        ({"live": True, "reviewed_only": True}, False),
        ({"live": True, "since": datetime(2026, 1, 1, tzinfo=UTC)}, False),
        ({"live": True, "page": "next"}, False),
        ({"live": True, "tags": ["deploy"]}, False),
        ({"live": True, "exclude_tags": ["wip"]}, False),
        # The every-tag switch with no tag narrows nothing.
        ({"live": True, "tags_every": True}, True),
    ],
    ids=["asked", "not_asked", "reviewed_only", "window", "page", "tags", "exclude_tags", "every"],
)
async def test_the_live_section_runs_only_for_an_undated_first_page(
    asked: _Asked, fields: dict[str, Any], live: bool
) -> None:
    """Fails when live sources, whose hits carry no date or tag, are asked under a date
    window, tags, excluded tags, a later page or `reviewed_only`, or are not asked when
    the request wants them."""
    plan = await loom_plan.build_plan(_input(**fields))
    assert ("live" in plan.sections) is live


async def test_the_knowledge_scope_is_prepared_after_consent_for_a_section_that_runs(
    asked: _Asked,
) -> None:
    """Fails when the knowledge scope is resolved before consent is narrowed, for a
    request that leaves knowledge out, or under `reviewed_only`, where the section is
    skipped."""
    asked.repo_namespace = "repo"
    plan = await loom_plan.build_plan(_input())
    assert asked.knowledge == [("all_mine", "repo", 1)]
    assert plan.knowledge is not None and plan.knowledge[0] == "scope"

    asked.knowledge.clear()
    for fields in ({"sections": ["memory", "profile"]}, {"reviewed_only": True}):
        assert (await loom_plan.build_plan(_input(**fields))).knowledge is None
    assert asked.knowledge == []


async def test_a_source_filter_may_select_the_catalogue_alone(
    asked: _Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `sources` with the catalogue as its one section is refused as a filter
    no section applies, or the catalogue does not get the scope the plan resolved, the
    namespaces and sources it reads with no second resolution."""
    from server.knowledge.app import knowledge_search
    from server.knowledge.app.knowledge_search import SearchScope
    from server.knowledge.app.source_filter import SourceSelection

    selection = SourceSelection.of(())
    scope = SearchScope((HOME,), (), selection)

    async def resolve(_input: Any, **_kw: Any) -> SearchScope:
        return scope

    monkeypatch.setattr(knowledge_search, "resolve_scope", resolve)
    plan = await loom_plan.build_plan(_input(sections=["catalog"], sources=["wiki"]))
    assert plan.sections == {"catalog"} and plan.source_scope is scope
    assert plan.selection is selection


T = datetime(2026, 1, 5, tzinfo=UTC)


def _skips(plan: Any) -> dict[str, str | None]:
    """The reason each registered section `plan` lists reports itself skipped for, None
    for one that runs."""
    import server.memory.app.loom_search.fanout  # noqa: F401 — registers the sections
    from server.memory.app.loom_search.sections import _SECTIONS

    out: dict[str, str | None] = {}
    for name, section in _SECTIONS.items():
        skipped = section.applies(plan)
        out[name] = None if skipped is None else skipped.reason
    return out


async def test_a_named_set_is_refused_beside_a_time_field(asked: _Asked) -> None:
    """Fails when a record time is served over a named set, which reads today's grants
    of namespaces a past search reads only one of."""
    from server.core.errors import PastTimeUnsupportedError

    with pytest.raises(PastTimeUnsupportedError, match="namespaces"):
        await loom_plan.build_plan(_input(namespaces=["kb"], known_as_of=T))
    assert asked.consent == []


async def test_at_a_record_time_documents_answer_and_todays_sections_are_skipped(
    asked: _Asked,
) -> None:
    """Fails when a search at a record time leaves its documents out, or runs a section
    that reads only what is held now instead of naming it `not_at_record_time`."""
    asked.repo_namespace = "repo"
    asked.tracker = _TRACKER
    plan = await loom_plan.build_plan(_input(known_as_of=T, live=False))
    assert plan.instants is not None and plan.knowledge_at is not None
    assert (plan.knowledge_at.known_as_of, plan.knowledge_at.namespace_scope) == (T, "this")
    assert (plan.namespace_scope, plan.namespaces, plan.repo_namespace) == ("this", (HOME,), "")
    assert asked.trackers == 0 and asked.knowledge == []
    skips = _skips(dataclasses.replace(plan, sections=frozenset({"live", *plan.sections})))
    assert skips["memory"] is None and skips["knowledge"] is None
    for name in ("profile", "conversations", "tracker", "catalog", "live"):
        assert skips[name] == "not_at_record_time", name


async def test_at_a_validity_time_documents_are_skipped_too(asked: _Asked) -> None:
    """Fails when documents, which hold no validity time, answer an `as_of` search."""
    plan = await loom_plan.build_plan(_input(as_of=T))
    assert plan.instants is not None and plan.knowledge_at is None
    skips = _skips(plan)
    assert skips["memory"] is None
    assert skips["knowledge"] == "not_at_record_time"


async def test_a_sent_search_mode_reaches_the_memory_search(asked: _Asked) -> None:
    """Fails when a `search_mode` the caller sent is dropped on the memory section, or
    an unsent one overrides memory's own default."""
    from server.memory.app.loom_search import fanout

    sent = fanout._memory_input(await loom_plan.build_plan(_input(search_mode="lexical")))
    assert sent.search_mode == "lexical"
    unsent = fanout._memory_input(await loom_plan.build_plan(_input()))
    assert "search_mode" not in unsent.model_fields_set


@pytest.mark.parametrize(
    ("fields", "people"),
    [(None, True), (["title", "content"], False), (["title", "owner"], True)],
)
async def test_the_memory_search_reads_the_people_only_when_fields_keeps_one(
    asked: _Asked, fields: list[str] | None, people: bool
) -> None:
    """Fails when a search.query whose `fields` keeps no people field reads its decision
    hits' records for the people the projection then leaves out, or one that keeps a
    people field reads none."""
    from server.memory.app.loom_search import fanout

    over = {"fields": fields} if fields else {}
    sent = fanout._memory_input(await loom_plan.build_plan(_input(**over)))
    assert sent._hit_people is people


def _readable(monkeypatch: pytest.MonkeyPatch, readable: set[str]) -> list[list[str]]:
    """Stand in `readable_named` with the caller reading `readable`; the name lists it
    was asked, each counting the rest unread."""
    named: list[list[str]] = []

    async def readable_named(org: str, namespace: str, names: list[str]) -> Any:
        named.append(names)
        return [n for n in names if n in readable], len([n for n in names if n not in readable])

    monkeypatch.setattr(loom_plan, "readable_named", readable_named)
    return named


async def test_a_named_set_reads_its_readable_names_alone(
    asked: _Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a named set's consent, code repository or tracker reach past its
    readable names, or its unread names go uncounted. A listed repository is one of the
    names: no repository search of its own is prepared beside the knowledge search,
    which would read every name of the set again without the request's tags."""
    named = _readable(monkeypatch, {"kb", "tracker-a", "repo"})
    asked.repo_namespace = "repo"
    asked.tracker = TrackerSearchPlan(ORG, ("tracker-a", "tracker-b"), math.inf, 2)
    names = ["kb", "tracker-a", "restricted", "repo", "missing"]
    plan = await loom_plan.build_plan(_input(namespaces=names))
    assert named == [names]
    assert (plan.named, plan.unread_count) == (("kb", "tracker-a", "repo"), 2)
    assert plan.repo_namespace == ""
    assert asked.knowledge == [("all_mine", "", 1)]
    assert isinstance(plan.tracker, TrackerSearchPlan)
    assert plan.tracker.namespaces == ("tracker-a",)
    assert asked.consent == [(ORG, ["kb", "tracker-a", "repo"])]


async def test_a_named_set_the_caller_reads_none_of_reads_nothing(
    asked: _Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request naming only namespaces the caller cannot read, or that do not
    exist, reads a fan-out, a repository, its sources, the tracker or a knowledge scope,
    or refuses a source it can no longer resolve, instead of skipping every section."""
    from server.knowledge.app import knowledge_search

    async def unresolved(_input: Any, **_k: Any) -> Any:
        raise AssertionError("no source is resolved over no namespace")

    monkeypatch.setattr(knowledge_search, "resolve_scope", unresolved)
    _readable(monkeypatch, set())
    asked.repo_namespace = "repo"
    asked.tracker = _TRACKER
    plan = await loom_plan.build_plan(_input(namespaces=["restricted", "missing"], sources=["s1"]))
    assert (plan.named, plan.unread_count) == ((), 2)
    assert (plan.namespaces, plan.repo_namespace, plan.tracker, plan.knowledge) == (
        (),
        "",
        None,
        None,
    )
    assert asked.trackers == 0 and asked.knowledge == [] and asked.consent == []
    assert "knowledge" in plan.sections


def test_the_memory_search_is_addressed_inside_what_its_leg_reads() -> None:
    """Fails when the memory search is addressed to a namespace its leg names unread or
    does not read, whose rows its term leg and graph seeds would serve: under a named set
    that leaves the addressed namespace out, or lists it past the memory limit, it is
    addressed to the set's first name."""
    from server.memory.app.loom_search.fanout import memory_home

    plan: Any = SimpleNamespace(namespace=HOME, named=None, namespaces=(HOME, "team-x"))
    assert memory_home(plan) == HOME
    plan.named, plan.namespaces = ("kb", HOME, "ops"), ("kb", HOME)
    assert memory_home(plan) == HOME
    plan.named, plan.namespaces = ("kb", "ops", HOME), ("kb", "ops")
    assert memory_home(plan) == "kb"
    plan.named, plan.namespaces = ("kb", "ops"), ("kb", "ops")
    assert memory_home(plan) == "kb"


async def test_a_link_filter_is_compiled_before_the_scope_and_skips_other_sections(
    asked: _Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a link filter is compiled after the knowledge scope is prepared, or a
    section that cannot apply it serves hits instead of naming it `filtered_out`."""
    from server.knowledge.app import knowledge_search

    compiled: list[tuple[Any, int]] = []

    async def compile_links(input: Any, **_k: Any) -> None:
        compiled.append((input.linked_to, len(asked.knowledge)))

    monkeypatch.setattr(knowledge_search, "compile_links", compile_links)
    asked.tracker = _TRACKER
    plan = await loom_plan.build_plan(_input(linked_to={"address": "issues/1.md"}))
    assert [(sent.address, prepared) for sent, prepared in compiled] == [("issues/1.md", 0)]
    assert len(asked.knowledge) == 1 and plan.filters == {"linked_to"}
    skips = _skips(dataclasses.replace(plan, sections=frozenset({"live", *plan.sections})))
    assert skips["knowledge"] is None
    for name in ("memory", "profile", "conversations", "tracker", "catalog", "live"):
        assert skips[name] == "filtered_out", name


async def test_a_refused_link_filter_refuses_the_request(
    asked: _Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a link filter the compile refuses is left to the knowledge section,
    so the request answers the other sections unfiltered."""
    from server.core.errors import ValidationError
    from server.knowledge.app import knowledge_search

    async def compile_links(input: Any, **_k: Any) -> None:
        raise ValidationError("not_linked: too many", reason="limit_exceeded")

    monkeypatch.setattr(knowledge_search, "compile_links", compile_links)
    with pytest.raises(ValidationError, match="too many"):
        await loom_plan.build_plan(_input(not_linked={"relations": ["fixes"], "direction": "in"}))
    assert asked.knowledge == []
    # A request that does not run the knowledge section compiles nothing.
    plan = await loom_plan.build_plan(
        _input(sections=["memory"], not_linked={"relations": ["fixes"], "direction": "in"})
    )
    assert plan.filters == {"not_linked"}


@pytest.mark.parametrize(
    "sent",
    [
        {"linked_to": {"address": "issues/1.md"}},
        {"not_linked": {"relations": ["fixes"], "direction": "in"}},
    ],
)
async def test_a_link_filter_is_refused_beside_a_time_field(
    asked: _Asked, sent: dict[str, Any]
) -> None:
    """Fails when a search at a record time reads today's links."""
    from server.core.errors import PastTimeUnsupportedError

    with pytest.raises(PastTimeUnsupportedError, match=next(iter(sent))):
        await loom_plan.build_plan(_input(known_as_of=T, **sent))


async def test_facets_are_compiled_before_the_scope_and_skip_other_sections(
    asked: _Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `facets` or `facet_counts` are resolved after the knowledge scope is
    prepared, or a section that cannot apply a facet filter serves hits instead of naming
    it `filtered_out`."""
    from server.knowledge.app import knowledge_search

    compiled: list[tuple[Any, Any, int]] = []

    async def compile_facets(input: Any, **_k: Any) -> None:
        compiled.append((input.facets, input.facet_counts, len(asked.knowledge)))

    monkeypatch.setattr(knowledge_search, "compile_facets", compile_facets)
    asked.tracker = _TRACKER
    plan = await loom_plan.build_plan(_input(facets={"component": "A"}))
    counted = await loom_plan.build_plan(_input(facet_counts=["component"]))
    assert compiled == [({"component": "A"}, None, 0), (None, ["component"], 1)]
    assert len(asked.knowledge) == 2
    assert plan.filters == {"facets"} and counted.filters == frozenset()
    skips = _skips(dataclasses.replace(plan, sections=frozenset({"live", *plan.sections})))
    assert skips["knowledge"] is None
    for name in ("memory", "profile", "conversations", "tracker", "catalog", "live"):
        assert skips[name] == "filtered_out", name


async def test_a_refused_facet_refuses_the_request(
    asked: _Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a facet the resolution refuses is left to the knowledge section, which
    serves it as an unavailable leg in an answer that drops its reason."""
    from server.knowledge.app import knowledge_search

    refusal = ValidationError("unknown facet 'nope'", reason="unknown_facet", field="nope")

    async def compile_facets(input: Any, **_k: Any) -> None:
        raise refusal

    monkeypatch.setattr(knowledge_search, "compile_facets", compile_facets)
    with pytest.raises(ValidationError) as got:
        await loom_plan.build_plan(_input(facets={"nope": "x"}))
    assert got.value is refusal and asked.knowledge == []
    # A request that does not run the knowledge section resolves nothing.
    plan = await loom_plan.build_plan(_input(sections=["memory"], facets={"nope": "x"}))
    assert plan.filters == {"facets"}


@pytest.mark.parametrize(
    "error",
    [BackendUnavailableError("down"), ScopeTooLargeError("past the bound")],
    ids=["unread", "too_large"],
)
async def test_fields_to_count_alone_that_cannot_be_read_leave_the_other_sections(
    asked: _Asked, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Fails when `facet_counts` alone, which filters nothing, fails the call because the
    declared fields or the scope could not be read, rather than leaving the knowledge
    section unavailable beside the others; a facet filter, and a field the resolution
    refuses, still refuse the request."""
    from server.knowledge.app import knowledge_search

    raised: list[Exception] = [error]

    async def compile_facets(input: Any, **_k: Any) -> None:
        raise raised[0]

    monkeypatch.setattr(knowledge_search, "compile_facets", compile_facets)
    plan = await loom_plan.build_plan(_input(facet_counts=["component"]))
    assert plan.knowledge is not None and plan.knowledge[0] is error
    assert asked.knowledge == [] and plan.filters == frozenset()
    with pytest.raises(type(error)):
        await loom_plan.build_plan(_input(facets={"component": "A"}))
    raised[0] = ValidationError("unknown facet 'nope'", reason="unknown_facet", field="nope")
    with pytest.raises(ValidationError) as got:
        await loom_plan.build_plan(_input(facet_counts=["nope"]))
    assert got.value is raised[0]


@pytest.mark.parametrize(
    "error",
    [
        BackendUnavailableError("down"),
        ValidationError("the cursor was not issued for this search", reason="cursor_invalid"),
    ],
    ids=["unread", "refused"],
)
async def test_a_failed_knowledge_scope_is_kept_for_its_section(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Fails when a knowledge scope whose read failed, or that its own checks refused,
    fails the call instead of leaving the other sections available."""

    async def failed(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(repo_docs, "resolve_repo_search", failed)
    asked = loom_plan.knowledge_input(_input(), "this", order="relevance")
    prepared, read = await loom_plan._prepare_knowledge(asked, "", None)
    assert prepared is error and not read.marked


@pytest.mark.parametrize(
    ("sent", "reason"),
    [
        ({"facets": {"state": "closed"}}, "filtered_out"),
        ({"linked_to": {"address": "issues/1.md"}}, "filtered_out"),
        ({"not_linked": {"relations": ["fixes"], "direction": "in"}}, "filtered_out"),
        ({"since": T}, "no_query"),
    ],
)
async def test_an_empty_query_under_a_filter_is_a_listing_the_knowledge_section_serves(
    asked: _Asked, monkeypatch: pytest.MonkeyPatch, sent: dict[str, Any], reason: str
) -> None:
    """An empty query under a facet, link or date filter is planned as a listing in date
    order, which `applied` names. The knowledge section lists; every other section is
    skipped, for the filter it cannot apply or else for the missing query, and either
    reason leaves the answer complete. Fails when the request is refused, ranked by
    relevance, or a section that cannot list answers."""
    from server.core.read_envelope import NARROWING_REASONS
    from server.knowledge.app import knowledge_search

    async def compiled(input: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(knowledge_search, "compile_links", compiled)
    monkeypatch.setattr(knowledge_search, "compile_facets", compiled)
    asked.tracker = _TRACKER
    plan = await loom_plan.build_plan(SearchInput(org=ORG, namespace=HOME, query="", **sent))
    assert plan.order == "recent" and plan.listing
    assert plan.order_applied is not None
    assert (plan.order_applied.field, plan.order_applied.reason) == ("order", "no_query")
    skips = _skips(dataclasses.replace(plan, sections=frozenset({"live", *plan.sections})))
    assert skips.pop("knowledge") is None
    assert skips.pop("catalog") is not None
    assert skips == {name: reason for name in skips}
    assert reason in NARROWING_REASONS and "filtered_out" in NARROWING_REASONS
