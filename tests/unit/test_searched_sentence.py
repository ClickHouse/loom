"""`searched.sentence` and `searched.told`: what an answer that found nothing says about
where it looked; which namespaces `memory.search` and `loom_search` say they searched
(`_where` of each handler); and the place of the sentence in the text of a tool result."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from server.assistant.api.models import AssistantAskOutput
from server.auth.context import set_current_auth
from server.core.read_envelope import Coverage, LegCoverage
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeSearchOutput
from server.knowledge.app import coverage_sources, knowledge_search, repo_docs
from server.knowledge.app.coverage_sources import SourcesUnread
from server.knowledge.app.knowledge_search import CheckedSearch, SearchRequest
from server.knowledge.app.repo_docs import RepoSearchRequest
from server.knowledge.app.source_access import ReadPlan
from server.memory.api.models_crud import MemoryGetOutput
from server.memory.api.models_loom_search import SearchOutput
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
from server.memory.app import private_notes, retrieval, searched
from server.memory.app.loom_search import fanout, handler
from server.memory.app.loom_search.sections import SearchPlan
from server.memory.app.search import handle_memory_search
from server.memory.app.search import handler as search_handler
from server.memory.domain.search_types import Looked, SearchHit
from server.observability import degradations
from server.settings import settings
from server.transport import lean_results
from tests.unit._search_plan import NO_DEADLINE, section_plan
from tests.unit.memory_search_fakes import install_search_fakes
from tests.unit.test_memory_search_parallel_legs import _scoped_auth

SEVEN = [f"ns-{i}" for i in range(7)]


@pytest.mark.parametrize(
    ("asked", "said"),
    [
        (
            {"namespaces": ["payments"], "private": True},
            "Searched: payments and your private notes, nothing else.",
        ),
        (
            {"namespaces": ["payments", "deploy"], "private": False},
            "Searched: payments, deploy, nothing else.",
        ),
        (
            {"namespaces": SEVEN, "private": True},
            "Searched: ns-0, ns-1, ns-2, ns-3, ns-4 and 2 more namespaces you can read"
            " and your private notes, nothing else.",
        ),
        (
            {"namespaces": SEVEN[:6], "private": False},
            "Searched: ns-0, ns-1, ns-2, ns-3, ns-4 and 1 more namespace you can read,"
            " nothing else.",
        ),
        (
            {"namespaces": ["payments"], "private": True, "unread": ["deploy", "ops"]},
            "Searched: payments and your private notes, nothing else."
            " Not searched in time: deploy, ops.",
        ),
        (
            {"namespaces": ["payments"], "private": False, "private_unread": True},
            "Searched: payments, nothing else. Not searched in time: your private notes.",
        ),
        (
            {"namespaces": [], "private": False, "unread": ["payments"]},
            "Not searched in time: payments.",
        ),
    ],
)
def test_wording(asked: dict[str, Any], said: str) -> None:
    assert searched.sentence(**asked) == f"Nothing found. {said}"


@pytest.mark.parametrize("notes", ["failed", "read"])
async def test_only_the_caller_reads_that_their_notes_were_not_searched(
    monkeypatch: pytest.MonkeyPatch, notes: Literal["failed", "read"]
) -> None:
    """The read of the notes failed, or only the question whether the caller has any did. A
    read that failed is not followed by the question, which would wait as long again."""

    async def asks(org: str, team: str) -> bool:
        assert notes == "read", "asked after the read of the notes failed"
        raise TimeoutError

    monkeypatch.setattr(private_notes, "searched", asks)
    degradations.begin()
    for i in range(20):  # a full list of notes drops this one, and the answer stays right
        degradations.partial("memory.search", f"step_{i}")
    told = await searched.told(
        "memory.search", "o", "ns", ["ns", "ns"], unread=["deploy", "ns"], notes=notes
    )
    assert told.own == (
        "Nothing found. Searched: ns, nothing else."
        " Not searched in time: deploy and your private notes."
    )
    assert told.team == (
        "Nothing found. Searched: ns and your private notes, nothing else."
        " Not searched in time: deploy."
    )


async def test_notes_an_entity_type_left_unread_are_named_to_the_team_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller's home holds no such type, so their notes were not searched: their
    `type_check` names the home. Fails when the caller's sentence says the notes were
    searched, or the team's sentence differs from that of a search that read them."""

    async def asks(org: str, team: str) -> bool:
        return True

    monkeypatch.setattr(private_notes, "searched", asks)
    told = await searched.told("memory.search", "o", "ns", ["ns"], notes="untyped")
    read = await searched.told("memory.search", "o", "ns", ["ns"], notes="read")
    assert told.own == "Nothing found. Searched: ns, nothing else."
    assert told.team == read.team == read.own


def _documents(*namespaces: str, repo: str = "", dropped: bool = False) -> Any:
    """The knowledge scope of a plan: documents of `namespaces`, and of `repo` when named,
    whose scope did not resolve when `dropped`."""
    base, extra = (SimpleNamespace(namespaces=read) for read in (namespaces, (repo,)))
    joined: Any = extra if repo and not dropped else None
    return RepoSearchRequest(base, joined, repo, 0.0, dropped), None  # type: ignore[arg-type]


async def _where(plan: SearchPlan, looked: dict[str, Looked] | None = None, **states: str) -> str:
    """What the search of `plan` says when its sections ended in `states`, none with a hit
    and each with what it did not read in `looked`. The team's ledger counts the same."""
    legs = [
        LegCoverage.model_validate({"leg": n, "state": s, "hits": 0}) for n, s in states.items()
    ]
    cov = Coverage(complete=True, summary="", legs=legs)
    out = SearchOutput(coverage=cov, memory={"results": []})
    left = {name: Looked() for name in states} | (looked or {})
    told = await handler._where(plan, cov, left, out)
    assert told.own == told.team
    return told.own


async def test_a_namespace_one_section_read_is_searched() -> None:
    """The knowledge section, cut, failed or with no scope at all, was to read the namespace
    that the memory section searched."""
    plan = section_plan("memory", "knowledge")
    cut = dataclasses.replace(plan, knowledge=_documents("home", "handbook"))
    assert await _where(cut, memory="searched", knowledge="cut_off") == (
        "Nothing found. Searched: home, nothing else. Not searched in time: handbook."
    )
    assert await _where(cut, memory="unavailable", knowledge="searched") == (
        "Nothing found. Searched: home, handbook, nothing else."
    )
    unresolved: Any = (RuntimeError(), None)
    named = dataclasses.replace(
        plan, namespaces=("payments",), named=("payments",), knowledge=unresolved
    )
    for memory, said in {
        "searched": "Searched: payments, nothing else.",
        "cut_off": "Not searched in time: payments.",
    }.items():
        assert await _where(named, memory=memory, knowledge="unavailable") == (
            f"Nothing found. {said}"
        )


@pytest.mark.parametrize("fails", [False, True])
async def test_the_notes_are_unread_when_the_section_that_reads_them_gave_no_answer(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Also when the question whether the caller can have any failed: nothing read them."""

    async def asks(org: str, team: str) -> bool:
        if fails:
            raise TimeoutError
        return True

    monkeypatch.setattr(private_notes, "searched", asks)
    plan = dataclasses.replace(
        section_plan("memory", "knowledge"), knowledge=_documents("home", "handbook")
    )
    for state in ("cut_off", "unavailable"):
        assert await _where(plan, memory=state, knowledge="searched") == (
            "Nothing found. Searched: home, handbook, nothing else."
            " Not searched in time: your private notes."
        )
    assert await _where(plan, memory="cut_off", knowledge="cut_off") == (
        "Nothing found. Not searched in time: home, handbook and your private notes."
    )
    assert await _where(plan, memory="skipped", knowledge="searched") == (
        "Nothing found. Searched: home, handbook, nothing else."
    )


async def test_a_repository_is_unread_when_neither_section_read_it() -> None:
    plan = dataclasses.replace(
        section_plan("memory", "knowledge"),
        repo_namespace="code",
        knowledge=_documents("home", repo="code"),
    )
    both = {"memory": "searched", "knowledge": "searched"}
    for dropped in ((), ("memory",), ("knowledge",)):
        looked = {leg: Looked(repo_dropped=True) for leg in dropped}
        assert await _where(plan, looked, **both) == (
            "Nothing found. Searched: home, code, nothing else."
        )
    unread = "Nothing found. Searched: home, nothing else. Not searched in time: code."
    neither = {leg: Looked(repo_dropped=True) for leg in both}
    assert await _where(plan, neither, **both) == unread
    unresolved = dataclasses.replace(plan, knowledge=_documents("home", repo="code", dropped=True))
    assert await _where(unresolved, neither, knowledge="searched") == unread
    # The memory search of an `all_mine` scope read the repository's namespace itself.
    fanned = dataclasses.replace(plan, namespaces=("home", "code"))
    assert await _where(fanned, neither, **both) == (
        "Nothing found. Searched: home, code, nothing else."
    )
    filtered = dataclasses.replace(plan, knowledge=_documents("home"))
    assert await _where(filtered, memory="skipped", knowledge="searched") == (
        "Nothing found. Searched: home, nothing else."
    )


async def test_a_named_set_asks_for_the_notes_about_the_namespace_memory_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def asks(org: str, team: str) -> bool:
        return team == "payments"

    monkeypatch.setattr(private_notes, "searched", asks)
    named = dataclasses.replace(
        section_plan("memory"), namespaces=("payments",), named=("payments",)
    )
    looked = {"memory": Looked(notes="read")}
    assert await _where(named, looked=looked, memory="searched") == (
        "Nothing found. Searched: payments and your private notes, nothing else."
    )


async def test_loom_search_names_what_its_sections_read_of_their_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The memory search ended before `deploy` and one of its reads failed; the knowledge
    search ended before `wiki`, on a hit its section then left out. The team's ledger does
    not say where a search ended, which can be on the caller's note."""
    memory = MemorySearchOutput(results=[], embedding_model="m", abstain=True)
    memory._looked = Looked(("deploy",), ["ops"])
    documents = KnowledgeSearchOutput(results=[], embedding_model="m")
    documents._unreached = ("wiki",)

    async def memory_leg(*_: Any, **__: Any) -> MemorySearchOutput:
        return memory

    async def knowledge_leg(request: RepoSearchRequest, _: ReadPlan) -> repo_docs.RepoSearch:
        renderer: Any = SimpleNamespace(marked=False)
        return repo_docs.RepoSearch(request, CheckedSearch(documents, None, renderer, [], 0), None)

    async def beside(search: Any, *_: Any, **__: Any) -> tuple[Any, SourcesUnread]:
        return await search, SourcesUnread(TimeoutError())

    async def no_more(hits: Any, *_: Any) -> Any:
        return hits

    monkeypatch.setattr(fanout, "memory_with_repo_decisions", memory_leg)
    monkeypatch.setattr(repo_docs, "run_repo_search", knowledge_leg)
    monkeypatch.setattr(coverage_sources, "beside", beside)
    monkeypatch.setattr(fanout, "served_hits", no_more)
    request, _ = _documents("home", "wiki")
    request.base.input = SimpleNamespace(top_k=5, org="acme")
    plan = dataclasses.replace(
        section_plan("memory", "knowledge"),
        namespaces=("home", "deploy", "ops"),
        knowledge=(request, ReadPlan("acme")),
    )
    degradations.begin()
    payload, cov = await fanout.search_sections(plan, NO_DEADLINE)
    out = SearchOutput(coverage=cov, memory=payload["memory"])
    told = await handler._where(plan, cov, payload[fanout.SERVED_LOOKED], out)
    assert told == (
        "Nothing found. Searched: home, nothing else. Not searched in time: ops.",
        "Nothing found. Searched: home, deploy, wiki, nothing else. Not searched in time: ops.",
    )


@pytest.mark.parametrize("scope_fails", [False, True])
async def test_a_dropped_repository_is_unread_when_the_request_lists_no_more_notes(
    monkeypatch: pytest.MonkeyPatch, scope_fails: bool
) -> None:
    """Its decisions and its documents failed after eight other notes: `degraded` names
    neither, and the sentence still says that the repository was not searched."""

    async def memory_search(input: MemorySearchInput) -> MemorySearchOutput:
        if input.namespace == "code":
            raise RuntimeError("decisions unreadable")
        return MemorySearchOutput(results=[], embedding_model="m", abstain=True)

    async def resolve(input: KnowledgeSearchInput, *, scope: Any = None) -> SearchRequest:
        if input.namespace == "code" and scope_fails:
            raise RuntimeError("scope unreadable")
        return SearchRequest(input, (input.namespace,), ())

    async def run(request: SearchRequest, _: ReadPlan) -> CheckedSearch:
        if request.namespaces == ("code",):
            raise RuntimeError("documents unreadable")
        renderer: Any = SimpleNamespace(marked=False)
        found = KnowledgeSearchOutput(results=[], embedding_model="m")
        return CheckedSearch(found, None, renderer, [], 0)

    async def beside(search: Any, *_: Any, **__: Any) -> tuple[Any, SourcesUnread]:
        return await search, SourcesUnread(TimeoutError())

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", memory_search)
    monkeypatch.setattr(knowledge_search, "resolve_search", resolve)
    monkeypatch.setattr(knowledge_search, "run_checked_search", run)
    monkeypatch.setattr(coverage_sources, "beside", beside)
    degradations.begin()
    for i in range(8):
        degradations.partial("search.query", f"step_{i}")
    asked = KnowledgeSearchInput(org="acme", namespace="home", query="deploy day")
    request = await repo_docs.resolve_repo_search(asked, repo_namespace="code")
    plan = dataclasses.replace(
        section_plan("memory", "knowledge"),
        repo_namespace="code",
        knowledge=(request, ReadPlan("acme")),
    )
    payload, cov = await fanout.search_sections(plan, NO_DEADLINE)
    assert not any("repo_" in note for note in degradations.current())
    out = SearchOutput(coverage=cov, memory=payload["memory"])
    told = await handler._where(plan, cov, payload[fanout.SERVED_LOOKED], out)
    assert told.own == ("Nothing found. Searched: home, nothing else. Not searched in time: code.")


async def _memory_says(**asked: Any) -> str:
    """What a memory.search over the fakes says over MCP."""
    degradations.begin()
    input = MemorySearchInput(org="o", agent="a", query="q", auto_touch=False, **asked)
    return (await search_handler._where(input, await handle_memory_search(input))).own


async def test_memory_search_names_only_the_namespaces_whose_vectors_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tier that ended the search with a hit it then abstained on leaves the next ones
    unread; a leg that failed open read nothing."""
    env = install_search_fakes(monkeypatch)
    monkeypatch.setattr(search_handler, "call_transport", lambda: "mcp")
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.95)
    env.hits_by_ns["team"] = [SearchHit("k", "semantic", "text", distance=0.45, rank_score=0.55)]
    set_current_auth(_scoped_auth("o", team="admin", deploy="viewer"))
    try:
        every = {"namespace": "team", "namespace_scope": "all_mine"}
        assert await _memory_says(**every) == "Nothing found. Searched: team, nothing else."
        env.hits_by_ns.clear()
        assert await _memory_says(**every) == "Nothing found. Searched: team, deploy, nothing else."

        async def fresh_part(q: Any, *, ch: Any = None) -> list[SearchHit]:
            if q.namespace == "team":
                raise RuntimeError("Code: 10. Not found column org: in block k String(size = 0)")
            return []

        monkeypatch.setattr(retrieval, "vector_search", fresh_part)
        assert await _memory_says(**every) == (
            "Nothing found. Searched: deploy, nothing else. Not searched in time: team."
        )
    finally:
        set_current_auth(None)


async def test_a_search_of_neither_section_says_nothing() -> None:
    plan = section_plan("tracker")
    assert await _where(plan, tracker="searched") == ""
    assert await _where(plan, tracker="searched", memory="skipped", knowledge="skipped") == ""


def test_the_text_starts_with_the_sentence_and_with_no_other_field_of_its_name() -> None:
    said = "Nothing found. Searched: payments, nothing else."
    answer = {"searched": said, "coverage": {"summary": "Searched memory."}}
    text = lean_results.tool_text(MemorySearchOutput, answer)
    assert text.startswith(f"{said}\nSearched memory.\n{{")
    miss = {"found": False, "searched": said}
    assert lean_results.tool_text(MemoryGetOutput, miss).startswith(f"{said}\n{{")
    asked = {
        "answer": "x",
        "searched": ["all sources"],
        "coverage": {"summary": "Searched documents."},
    }
    assert lean_results.tool_text(AssistantAskOutput, asked).startswith("Searched documents.\n{")
