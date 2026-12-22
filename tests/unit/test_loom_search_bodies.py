"""What each memory hit of `search.query` carries: an unset `bodies` serves memory.search's
own default, the write-time clip, at every `top_k` and whatever `bodies` the namespace's
retrieval defaults set, which refuse no `reviewed_only` call; `excerpt` cuts it to
`memory_search_excerpt_chars`; `unit` serves the stored value whole; a decision row is
served as stored under every value but `none`; each hit carries its ranking terms only
under `explain: true`; and over MCP an unset `bodies` leans as `excerpt`, adding no
knowledge-hit tags and no conversation `msg_id`."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as repo
from server.knowledge.api.models_knowledge import KnowledgeSearchOutput
from server.memory.api.models_search import MemorySearchInput
from server.memory.domain.excerpt import EXCERPT_LIMIT, build_excerpt
from server.memory.domain.search_types import SearchHit
from server.transport.lean_results import lean_search_result
from server.transport.mcp_defaults import coerce_search_arguments
from tests.unit._search_plan import NO_DEADLINE, search_plan, turns_found
from tests.unit.checked_repo_search_fakes import install_repo_search
from tests.unit.memory_search_fakes import install_search_fakes

QUERY = "when does the deploy run"
VALUE = "The deploy runs at noon on weekdays, after the review. " * 55  # 3,025 characters
DECISION = "Shard the cache by tenant, since one tenant's burst evicted the others. " * 4


def _row(key: str, text: str, memory_type: str = "semantic", sim: float = 0.8) -> SearchHit:
    return SearchHit(
        memory_key=key,
        memory_type=memory_type,
        content_excerpt=text,
        distance=1.0 - sim,
        rank_score=sim,
    )


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """One real memory.search under each search, its vector leg answering a 3,000-character
    row by its write-time clip and a short decision, every other section empty. Returns the
    stored values `bodies: "unit"` reads, by key."""
    from server.memory.app.loom_search import fanout
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.30, raising=False)
    state = install_search_fakes(monkeypatch)
    state.hits_by_ns["ns"] = [
        _row("deploy", build_excerpt(VALUE, memory_key="deploy")),
        _row("decision:shard", DECISION, memory_type="decision", sim=0.7),
    ]
    values = {"deploy": VALUE, "decision:shard": DECISION}

    async def get_many(identity: Any, keys: list[str], **_: Any) -> list[Any]:
        return [SimpleNamespace(memory_key=k, value=values[k], sensitivity="") for k in keys]

    async def nothing(*a: Any, **k: Any) -> Any:
        return []

    async def all_hits(hits: Any, *a: Any) -> Any:
        return hits

    async def no_turns(*a: Any) -> Any:
        return turns_found([])

    async def namespaces(org: str, ns: str, scope: Any) -> tuple[list[str], list[str]]:
        return [ns], []

    async def knowledge(inp: Any, *, repo_namespace: str) -> Any:
        return KnowledgeSearchOutput(results=[], embedding_model="fake")

    monkeypatch.setattr(repo, "get_many_by_keys", get_many)
    monkeypatch.setattr(fanout, "search_profile", nothing)
    monkeypatch.setattr(fanout, "_conversation_leg", no_turns)
    monkeypatch.setattr(fanout, "tracker_leg", nothing)
    monkeypatch.setattr(fanout, "served_hits", all_hits)
    monkeypatch.setattr(fanout, "request_scope", lambda: None)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", namespaces)
    monkeypatch.setattr("server.memory.app.loom_search.answer_first.precision_floor", lambda: 0.0)
    install_repo_search(monkeypatch, knowledge)
    return values


def _memory_hits(**fields: Any) -> list[dict[str, Any]]:
    """The memory hits `search.query` serves, as sent."""
    from server.memory.app.loom_search import fanout

    async def run() -> dict[str, Any]:
        plan = await search_plan(
            org="o", namespace="ns", query=QUERY, namespace_scope="this", **fields
        )
        return (await fanout.search_sections(plan, NO_DEADLINE))[0]

    return list(asyncio.run(run())["memory"]["results"])


def _searched(**fields: Any) -> dict[str, str]:
    """Each memory hit's body as `search.query` serves it, by key."""
    return {h["memory_key"]: h["content_excerpt"] for h in _memory_hits(**fields)}


def _memory_searched(**fields: Any) -> dict[str, str]:
    """Each hit's body as `memory.search` serves it, by key."""
    from server.memory.app.search import handle_memory_search

    asked = MemorySearchInput(
        org="o", namespace="ns", agent="*", query=QUERY, namespace_scope="this", **fields
    )
    out = asyncio.run(handle_memory_search(asked))
    return {h.memory_key: h.content_excerpt for h in out.results}


@pytest.mark.parametrize("top_k", [5, 50])
def test_an_unset_bodies_serves_the_write_time_clip_as_memory_search_does(stored, top_k):
    """Fails when an unset `bodies` serves another tier than memory.search's default at
    some `top_k`."""
    served = _searched(top_k=top_k)
    assert len(served["deploy"]) == EXCERPT_LIMIT
    assert served["deploy"] == build_excerpt(VALUE, memory_key="deploy")
    assert served == _memory_searched(top_k=top_k)


def _namespace_bodies(monkeypatch: pytest.MonkeyPatch, bodies: str) -> None:
    """The namespace's retrieval defaults set `bodies`."""
    from server.memory.app import namespace_retrieval_defaults

    async def defaults(org: str, namespace: str, ch: Any = None) -> dict[str, Any]:
        return {"bodies": bodies}

    monkeypatch.setattr(namespace_retrieval_defaults, "resolve", defaults)


@pytest.mark.parametrize("default", ["excerpt", "none", "unit"])
def test_an_unset_bodies_serves_the_clip_whatever_the_namespace_default(
    stored, monkeypatch, default
):
    """A namespace's `bodies` default shapes memory.search's unset `bodies`, never
    search.query's: fails when the default reaches the memory section."""
    _namespace_bodies(monkeypatch, default)
    clip = build_excerpt(VALUE, memory_key="deploy")
    assert _memory_searched()["deploy"] != clip
    assert _searched()["deploy"] == clip


def test_reviewed_only_is_served_where_the_namespace_default_is_unit(stored, monkeypatch):
    """search.query refuses `reviewed_only` beside a `unit` body only when the call sends
    it: fails when a namespace's `unit` default refuses a call that sent no `bodies`."""
    from server.core.errors import ValidationError

    _namespace_bodies(monkeypatch, "unit")
    _memory_hits(reviewed_only=True)
    with pytest.raises(ValidationError, match="reviewed_only"):
        _memory_hits(reviewed_only=True, bodies="unit")


def test_an_excerpt_is_cut_to_the_excerpt_length(stored):
    from server.settings import settings

    served = _searched(bodies="excerpt")["deploy"]
    assert len(served) <= settings.memory_search_excerpt_chars
    assert build_excerpt(VALUE, memory_key="deploy").startswith(served.rstrip("…"))


def test_a_unit_body_is_the_stored_value(stored):
    assert _searched(bodies="unit")["deploy"] == stored["deploy"]


@pytest.mark.parametrize(
    ("bodies", "kept"),
    [(None, True), ("excerpt", True), ("full", True), ("unit", True), ("none", False)],
)
def test_a_decision_is_served_as_stored_under_every_bodies_but_none(stored, bodies, kept):
    served = _searched(**({} if bodies is None else {"bodies": bodies}))["decision:shard"]
    assert served == (DECISION if kept else "")


@pytest.mark.parametrize(("explain", "kept"), [(None, False), (False, False), (True, True)])
def test_explain_carries_each_memory_hits_ranking_terms(stored, explain, kept):
    """memory.search sends `explanation` and `score_components` only under `explain: true`,
    so search.query's memory leg passes a true `explain` on: fails when it does not, or
    when an unset or false one keeps them."""
    terms = {"explanation", "score_components"}
    hits = _memory_hits(**({} if explain is None else {"explain": explain}))
    assert hits
    for h in hits:
        assert terms & h.keys() == (terms if kept else set()), h["memory_key"]


def _payload() -> dict[str, Any]:
    return {
        "memory": {"results": []},
        "knowledge": {
            "results": [{"source_uri": "docs/runbook.md", "content": "noon", "tags": ["ops"]}]
        },
        "conversations": {"results": [{"ref": "s1#4", "content_excerpt": "noon", "msg_id": "m-4"}]},
    }


def test_an_unset_bodies_leans_as_an_excerpt_over_mcp():
    """Fails when an unset `bodies` keeps the tags or the `msg_id` only `full` and `unit`
    keep."""
    arguments: dict[str, Any] = {"query": QUERY}
    coerce_search_arguments(arguments)
    out = lean_search_result(_payload(), arguments, "home")
    assert "tags" not in out["knowledge"]["results"][0]
    assert "msg_id" not in out["conversations"]["results"][0]
    kept = lean_search_result(_payload(), {**arguments, "bodies": "full"}, "home")
    assert kept["knowledge"]["results"][0]["tags"] == ["ops"]
    assert kept["conversations"]["results"][0]["msg_id"] == "m-4"
