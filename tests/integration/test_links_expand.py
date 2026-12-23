"""`expand.links` against a running server and its ClickHouse: `knowledge.search` and
`search.query` over HTTP and `loom_search` over MCP, on `core` and on `context`, whose
listing hides `expand`, serve each knowledge hit's readable links under `linked`, the
hits ranked as without it, and no transport names `expand` in `ignored_args`; the
Python SDK's answers carry the same `linked` as HTTP's.

A defect these fail on: an op or a transport that drops `expand` or `linked`, a
transport whose ranking moves with the expansion, or an SDK path that loses the field.
A reader of `pub` alone reads `p`'s link to `q`, one of both namespaces all three of
`p`'s links; what a reader of another namespace must not see is checked in
`test_cross_principal_leakage.py`. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._linked_items import LinkedWorld, hit_of, linked_to, linked_world, post

pytestmark = pytest.mark.usefixtures("ch_target_required")

EXPAND: dict[str, Any] = {"links": {}}


@pytest.fixture
def world(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> LinkedWorld:
    return linked_world(control_plane_url, mint_test_token, ch_client)


def _ranked(results: list[dict[str, Any]]) -> list[tuple[str, Any]]:
    return [(h["source_uri"], h.get("score")) for h in results]


def _knowledge(base: str, token: str, w: LinkedWorld, **body: Any) -> dict[str, Any]:
    request = {"org": w.org, "namespace": w.pub, "query": w.word, "namespace_scope": "this"}
    request |= {"search_mode": "lexical", "coverage": "full"}
    return post(base, token, "knowledge.search", {**request, **body})


def _query(base: str, token: str, w: LinkedWorld, **body: Any) -> dict[str, Any]:
    request = {"org": w.org, "namespace": w.pub, "query": w.word, "namespace_scope": "this"}
    return post(base, token, "search.query", {**request, **body})


def _loom_search(base: str, token: str, toolset: str, arguments: dict[str, Any]) -> dict[str, Any]:
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_search", "arguments": arguments},
    }
    r = httpx.post(
        f"{base}/mcp?toolset={toolset}",
        json=call,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=120.0,
    )
    assert r.status_code == 200, r.text[:600]
    result = r.json()["result"]
    assert result["isError"] is False, result
    return dict(result["structuredContent"])


def test_expand_over_search_query_and_knowledge_search(
    control_plane_url: str, mint_test_token: Callable[..., str], world: LinkedWorld
) -> None:
    """Fails when an op or a transport drops `expand` or `linked`, names `expand` in
    `ignored_args`, or ranks its hits otherwise with it."""
    base, w = control_plane_url, world
    reader = w.reader(mint_test_token, w.pub)

    plain = _knowledge(base, reader, w)
    expanded = _knowledge(base, reader, w, expand=EXPAND)
    assert _ranked(expanded["results"]) == _ranked(plain["results"])
    assert w.q in linked_to(hit_of(expanded["results"], w.p))
    assert "expand" not in expanded.get("ignored_args", ())
    assert any(leg["leg"] == "links_expand" for leg in expanded["coverage"]["legs"])

    sections = _query(base, reader, w, expand=EXPAND)
    unexpanded = _query(base, reader, w)
    hits = sections["knowledge"]["results"]
    assert _ranked(hits) == _ranked(unexpanded["knowledge"]["results"])
    assert w.q in linked_to(hit_of(hits, w.p))
    assert "expand" not in sections.get("ignored_args", ())

    # `loom_search` reads the caller's home namespace, `pub` for this reader; `context`
    # serves `expand` although its listing hides it.
    arguments = {"query": w.word, "namespace_scope": "this", "expand": EXPAND}
    for toolset in ("core", "context"):
        over_mcp = _loom_search(base, reader, toolset, arguments)
        served = hit_of(over_mcp["knowledge"]["results"], w.p)
        assert linked_to(served) == linked_to(hit_of(hits, w.p)), toolset
        assert "expand" not in over_mcp.get("ignored_args", ()), toolset


async def test_sdk_expand_equals_http(
    control_plane_url: str, mint_test_token: Callable[..., str], world: LinkedWorld
) -> None:
    """Fails when an SDK answer's `linked` or `linked_cut` is not the HTTP answer's for
    the same reader and request. The reader reads both namespaces, so `p` has three
    links and a limit of one cuts it, with the count and the fetch of the rest."""
    from loom import Agent

    base, w = control_plane_url, world
    reader = w.reader(mint_test_token, w.pub, w.restricted)
    expand = {"links": {"limit": 1}}
    http_query = hit_of(_query(base, reader, w, expand=expand)["knowledge"]["results"], w.p)
    http_search = hit_of(
        _knowledge(base, reader, w, expand=expand, search_mode="hybrid")["results"], w.p
    )
    async with Agent(
        org=w.org, namespace=w.pub, agent="reader", base_url=base, api_key=reader
    ) as agent:
        answer = await agent.client.search.query(
            {"query": w.word, "namespace_scope": "this", "expand": expand}
        )
        page = await agent.knowledge.search_page(
            w.word, order="relevance", namespace_scope="this", expand=expand
        )
    sdk_query = hit_of(answer["knowledge"]["results"], w.p)
    sdk_search = hit_of(page.raw["results"], w.p)
    for sdk, http in ((sdk_query, http_query), (sdk_search, http_search)):
        cut = http["linked_cut"]
        assert (cut["reason"], cut["remaining"], cut["next"]["op"]) == ("limit", 2, "knowledge.get")
        assert sdk["linked"] == http["linked"]
        assert sdk["linked_cut"] == cut
