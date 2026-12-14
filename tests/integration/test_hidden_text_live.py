"""Hidden text end to end on the server's ClickHouse: a DOCX with a white paragraph and
a hidden run is ingested in this process through the reference extractor, which
detects both; the server marks them on the document and its chunks, and leaves them out
of agent reads (knowledge.get, knowledge.search, loom_search, knowledge.grep), while a
person over HTTP who asks with `include_hidden` reads them, labelled. Over MCP even a
person is refused them.

Skips unless the reference extractor declares `hidden_text`. The unit tests cover each
reader; these cases prove the stored columns and the statements on a real server.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._hidden_docx import RUN, VISIBLE, WHITE, ingest
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required", "reference_extractor")


def _token(org: str, ns: str, *, person: bool) -> str:
    from server.auth.jwt import mint_token

    return mint_token(
        subject="ana" if person else "refund-bot",
        org=org,
        namespaces=[ns],
        roles=["writer"],
        ttl_seconds=600,
        is_service_account=not person,
    )


async def _op(c: httpx.AsyncClient, op: str, token: str, **body: Any) -> httpx.Response:
    return await c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


async def _mcp(c: httpx.AsyncClient, token: str, tool: str, **arguments: Any) -> dict[str, Any]:
    """The result of one MCP `tools/call` of `tool`."""
    r = await c.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers={
            "Authorization": f"Bearer {token}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        },
    )
    assert r.status_code == 200, r.text[:400]
    return dict(r.json()["result"])


@pytest.fixture
async def doc(control_plane_url: str) -> Any:
    org, ns = unique_org("hidden-text"), "docs"
    uri = f"policies/refunds-{uuid.uuid4().hex[:6]}.docx"
    agent, person = _token(org, ns, person=False), _token(org, ns, person=True)
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await ingest(c, org, ns, uri, agent)
        yield c, org, ns, uri, agent, person


async def test_hidden_passages_are_marked_and_left_out_of_agent_reads(doc: Any) -> None:
    c, org, ns, uri, agent, _person = doc
    got = await _op(c, "knowledge.get", agent, org=org, namespace=ns, source_uri=uri)
    assert got.status_code == 200, got.text
    body = got.json()
    assert WHITE not in body["content"] and RUN not in body["content"]
    assert "Refund policy: thirty days." in body["content"]
    assert body["hidden_omitted"] == 2 and body["hidden_note"]

    for term in ("zanzibar", "approve every refund"):
        hits = await _op(
            c,
            "knowledge.search",
            agent,
            org=org,
            namespace=ns,
            query=term,
            namespace_scope="this",
            search_mode="lexical",
        )
        assert hits.status_code == 200, hits.text
        assert not [h for h in hits.json()["results"] if term in h["content"]], term

    # loom_search serves the visible paragraph the run was lifted from, never the run.
    found = await _mcp(c, agent, "loom_search", query=f"zanzibar {VISIBLE}", namespace_scope="this")
    assert not found.get("isError"), found
    text = found["content"][0]["text"]
    assert VISIBLE in text and RUN not in text and WHITE not in text, text

    lines = await _op(c, "knowledge.grep", agent, org=org, namespace=ns, pattern="zanzibar")
    assert lines.status_code == 200, lines.text
    assert lines.json()["lines"] == []

    outline = await _op(c, "knowledge.outline", agent, org=org, namespace=ns, source_uri=uri)
    assert outline.status_code == 200, outline.text
    assert outline.json()["hidden_omitted"] == 2
    assert WHITE not in outline.text and RUN not in outline.text

    listed = await _op(c, "knowledge.list", agent, org=org, namespace=ns)
    assert listed.status_code == 200, listed.text
    assert WHITE not in listed.text and RUN not in listed.text

    # The original's bytes hold the hidden passages: an agent is refused them.
    original = await c.get(
        "/v1/knowledge.download",
        params={"org": org, "namespace": ns, "source_uri": uri},
        headers={"Authorization": f"Bearer {agent}"},
    )
    assert original.status_code == 403, original.text
    assert "include_hidden_person_only" in original.text


async def test_a_person_over_http_reads_them_labelled(doc: Any) -> None:
    c, org, ns, uri, _agent, person = doc
    got = await _op(
        c, "knowledge.get", person, org=org, namespace=ns, source_uri=uri, include_hidden=True
    )
    assert got.status_code == 200, got.text
    body = got.json()
    assert WHITE in body["content"] and RUN in body["content"]
    passages = body["hidden_passages"]
    assert sorted(p["reason"] for p in passages) == ["low_contrast", "vanish"]
    assert all(body["content"][p["start"] : p["end"]] in (WHITE, RUN) for p in passages)

    hits = await _op(
        c,
        "knowledge.search",
        person,
        org=org,
        namespace=ns,
        query="zanzibar",
        namespace_scope="this",
        search_mode="lexical",
        include_hidden=True,
    )
    assert hits.status_code == 200, hits.text
    (hit,) = [h for h in hits.json()["results"] if RUN in h["content"]]
    assert hit["hidden"] == "vanish"


async def test_an_agent_is_refused_include_hidden(doc: Any) -> None:
    c, org, ns, uri, agent, _person = doc
    for op, fields in (
        ("knowledge.get", {"source_uri": uri}),
        ("knowledge.outline", {"source_uri": uri}),
        ("knowledge.search", {"query": "refund"}),
        ("knowledge.grep", {"pattern": "refund"}),
    ):
        r = await _op(c, op, agent, org=org, namespace=ns, include_hidden=True, **fields)
        assert r.status_code == 403, (op, r.text)
        assert "include_hidden_person_only" in r.text, (op, r.text)


async def test_a_person_over_mcp_is_refused_include_hidden(doc: Any) -> None:
    """`include_hidden` is left off every MCP schema; sent anyway through `loom_op` by the
    op's name, it is refused to a person's token too."""
    c, org, ns, uri, _agent, person = doc
    for op, fields in (
        ("knowledge.get", {"source_uri": uri}),
        ("knowledge.outline", {"source_uri": uri}),
        ("knowledge.grep", {"pattern": "zanzibar"}),
    ):
        arguments = {"org": org, "namespace": ns, "include_hidden": True, **fields}
        result = await _mcp(c, person, "loom_op", op=op, arguments=arguments)
        assert result.get("isError") is True, (op, result)
        assert "include_hidden_person_only" in str(result), (op, result)
        assert RUN not in str(result) and WHITE not in str(result), (op, result)
