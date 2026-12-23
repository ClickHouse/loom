"""`search.query` takes `rerank`, the reranker of its knowledge section's fused head: it
reaches that section's `knowledge.search` input, is checked as `knowledge.search` checks
it, sends nothing when the only hits are the live section's, and stays out of every MCP
listing while a call that sends it is served."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.core.read_envelope import Coverage
from server.knowledge.app import knowledge_search
from server.memory.api.models_loom_search import SearchInput
from server.memory.app import rerank
from server.memory.app.loom_search import plan as loom_plan
from server.memory.app.loom_search.sections import SearchPlan
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import MCP_TOOLSETS
from server.settings import settings
from server.transport import mcp_tools
from server.transport.mcp_schemas import _strip_blob_fields_from_knowledge, model_schema


def _input(**fields: Any) -> SearchInput:
    return SearchInput(org="acme", namespace="team", query="lamp wicks", **fields)


def test_the_reranker_reaches_the_knowledge_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the knowledge section searches with another reranker than the request
    named, or names one where the request left the deployment's default."""
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"fixture": "https://r.example/v1"}')
    for named in ("fixture", "none", "builtin:cohere", ""):
        assert (
            loom_plan.knowledge_input(_input(rerank=named), "this", order="relevance").rerank
            == named
        )
    assert loom_plan.knowledge_input(_input(), "all_mine", order="relevance").rerank == ""


@pytest.mark.parametrize("named", ["https://r.example/v1", "nowhere"])
def test_a_url_or_a_name_no_endpoint_holds_is_refused(
    monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """Fails when a request may send a URL, or a name the deployment does not configure,
    instead of a 422 listing what it may send."""
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"fixture": "https://r.example/v1"}')
    with pytest.raises(ValidationError, match=r"rerank takes a name, not a URL.*\(fixture\)"):
        _input(rerank=named)


async def test_a_search_whose_only_hits_are_live_makes_no_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when search.query sends its reranker anything while its only hits come from
    its live section: the live section is never reranked, and a knowledge section with
    no indexed hit has no head to send."""
    from server.knowledge.app import live_search, source_access
    from server.knowledge.app.live_provider_search import LiveProviderHit
    from server.memory.app.loom_search import fanout
    from tests.unit._search_plan import NO_DEADLINE, search_plan

    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"fixture": "https://r.example/v1"}')
    sent: list[Any] = []

    async def post(url: str, body: Any, headers: Any, read_s: Any = None) -> Any:
        sent.append(body)
        raise AssertionError("no call is made")

    class _Embedder:
        model_name = "m"

        async def embed(self, text: str) -> list[float]:
            return [1.0]

    def no_documents(*_a: Any, **_kw: Any) -> Any:
        async def run(namespaces: list[str]) -> list[tuple[str, list[Any]]]:
            return [(namespaces[0], [])]

        return run

    async def first(input: Any, namespaces: list[str], search: Any, **_kw: Any) -> Any:
        return await search(namespaces)

    async def readable(org: str, namespace: str, names: list[str]) -> list[str]:
        return ["team"]

    async def resolve(inp: Any, *, scope: Any = None) -> knowledge_search.SearchRequest:
        return knowledge_search.SearchRequest(inp.model_copy(deep=True), (inp.namespace,), ())

    async def prepare(
        org: str, _ns: Any, *, keeps_stale: bool = False, counts_left_out: bool = False
    ) -> Any:
        return source_access.ReadPlan(org, keeps_stale=keeps_stale, counts_left_out=counts_left_out)

    async def home(_org: str, namespace: str, *_a: Any) -> tuple[list[str], list[str]]:
        return [namespace], []

    hit = LiveProviderHit("page-1", "Lamp wicks", "https://example.com/p1", "notion", "Trim.")
    # The live section names each hit's source from the contribution's authority.
    authority = SimpleNamespace(source=SimpleNamespace(namespace="team", name="notion"))
    found = live_search.LiveResult(
        (live_search.Contribution(authority, (hit,), principal="p"),),  # type: ignore[arg-type]
        0.0,
    )

    async def live(*_a: Any, **_kw: Any) -> live_search.LiveResult:
        return found

    async def published(result: live_search.LiveResult) -> live_search.LiveResult:
        return result

    monkeypatch.setattr(rerank, "_post", post)
    monkeypatch.setattr(knowledge_search, "get_embedder", _Embedder)
    monkeypatch.setattr(knowledge_search, "_namespaces_search", no_documents)
    monkeypatch.setattr(knowledge_search, "_search_private_first", first)
    monkeypatch.setattr(knowledge_search, "readable_namespaces", readable)
    monkeypatch.setattr(knowledge_search, "resolve_search", resolve)
    monkeypatch.setattr("server.memory.app.loom_search.plan.prepare", prepare)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", home)
    monkeypatch.setattr(live_search, "search", live)
    monkeypatch.setattr(live_search, "publish", published)
    plan = await search_plan(
        org="acme",
        namespace="team",
        query="lamp wicks",
        namespace_scope="this",
        sections=["knowledge"],
        live=True,
        rerank="fixture",
    )
    payload, cov = await fanout.search_sections(plan, NO_DEADLINE)
    assert [h.title for h in payload["live"].results] == ["Lamp wicks"]
    assert payload["knowledge"]["results"] == [] and sent == []
    legs = {leg.leg: leg for leg in cov.legs}
    rerank_legs = {name: leg.rerank for name, leg in legs.items()}
    assert rerank_legs["live"] is None
    knowledge = rerank_legs["knowledge"]
    assert knowledge is not None and (knowledge.state, knowledge.reason) == ("skipped", "too_few")


def test_rerank_is_hidden_from_the_mcp_listing() -> None:
    schema = model_schema(OPERATIONS_BY_NAME["search.query"].input_model)
    assert "rerank" in schema["properties"]
    listed = _strip_blob_fields_from_knowledge("search.query", schema)
    assert "rerank" not in listed["properties"] and "query" in listed["properties"]


@pytest.mark.parametrize("toolset", MCP_TOOLSETS)
def test_no_tier_lists_rerank_on_loom_search(toolset: str) -> None:
    """Fails when a tier's `loom_search` lists `rerank`, a property every turn of every
    session pays for; every tier lists one `loom_search`, `assistant` with the inputs
    `ASSISTANT_OP_INPUTS` names."""
    tools = asyncio.run(mcp_tools._tools_descriptor(toolset=toolset))
    searches = [d for d in tools if d["name"] == "loom_search"]
    assert len(searches) == 1
    for search in searches:
        assert "query" in search["inputSchema"]["properties"]
        assert "rerank" not in search["inputSchema"]["properties"]


def test_a_loom_search_call_that_sends_rerank_is_served_with_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `loom_search`, which does not list `rerank`, drops it from a call that
    sends it, or names it in `ignored_args`: a hidden field is served when sent."""
    from server.memory.app.loom_search import handler
    from tests.unit._search_plan import answered
    from tests.unit.test_loom_search_mcp_render import _make_harness

    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"fixture": "https://r.example/v1"}')
    call, _ = _make_harness(monkeypatch)
    asked: list[str] = []

    async def sections(plan: SearchPlan, deadline: Any) -> tuple[dict[str, Any], Coverage]:
        asked.append(plan.input.rerank)
        return answered({"memory": {"results": []}, "knowledge": {"results": []}})

    monkeypatch.setattr(handler, "search_sections", sections)
    result = call("s1", {"query": "lamp wicks", "rerank": "fixture"}, "unused")
    assert not result.get("isError") and asked == ["fixture"]
    assert "ignored_args" not in result["structuredContent"]
    assert "ignored" not in result["content"][0]["text"]
