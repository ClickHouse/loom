"""Shaped search replies against a running server and its ClickHouse: `snippet_chars` cuts
each document hit around the literal and names the read of its whole passage, `fields`
keeps the named hit fields and each hit's address and `source_class` while the read
receipts still name each passage, an unknown name is refused before any leg runs, and
`format: "table"` holds the same hits in the same order, on `knowledge.search` and on the
knowledge section of `search.query`, over HTTP and over MCP."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity, past_rate_limit

pytestmark = pytest.mark.usefixtures("ch_target_required")

NEEDLE = "x-ab-12"
QUERY = "harbour pilot rota"
_WORDS = "the harbour pilot boards at the outer buoy before the rota turns "
# What a projected document hit keeps beside the named fields: its address and its label;
# `next` and `_meta` only where it has one.
FLOOR = {"source_uri", "namespace", "ref", "next", "source_class"} | {
    "audience_label",
    "machine_authored",
    "_meta",
}
# The tables a search leg reads, which a refused call never reaches.
_LEG_TABLES = frozenset(
    {
        "loom.chunks",
        "loom.chunk_vectors",
        "loom.chunk_terms",
        "loom.memory",
        "loom.memory_embeddings",
    }
)


def _passage(length: int, at: int) -> str:
    text = (_WORDS * (length // len(_WORDS) + 1))[:length]
    return text[:at] + f" {NEEDLE} " + text[at + len(NEEDLE) + 2 :]


def _client(base: str, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


async def _post(
    c: httpx.AsyncClient, op: str, me: dict[str, str], request_id: str = "", **body: Any
) -> httpx.Response:
    headers = {"X-Request-Id": request_id} if request_id else None
    sent = {"org": me["org"], "namespace": me["namespace"], **body}
    return await past_rate_limit(lambda: c.post(f"/v1/{op}", json=sent, headers=headers))


async def _answer(
    c: httpx.AsyncClient, op: str, me: dict[str, str], request_id: str = "", **body: Any
) -> dict[str, Any]:
    r = await _post(c, op, me, request_id, **body)
    assert r.status_code == 200, r.text
    answer = dict(r.json())
    assert "ignored_args" not in answer, answer["ignored_args"]
    return answer


async def _write(c: httpx.AsyncClient, me: dict[str, str], texts: dict[str, str]) -> None:
    entries = [{"source_uri": uri, "title": uri, "content": t} for uri, t in texts.items()]
    r = await _post(c, "knowledge.bulk_add", me, entries=entries, replace=True)
    assert r.status_code == 200, r.text


async def _both(c: httpx.AsyncClient, me: dict[str, str], **body: Any) -> list[dict[str, Any]]:
    """The answers of `knowledge.search` and of `search.query`'s knowledge section."""
    alone = await _answer(
        c, "knowledge.search", me, query=QUERY, namespace_scope="this", top_k=10, **body
    )
    section = await _answer(c, "search.query", me, query=QUERY, sections=["knowledge"], **body)
    return [alone, section["knowledge"]]


def _refs(listed: dict[str, Any]) -> list[str]:
    """The refs of a list of hits, in order, whether sent as objects or as a table."""
    if "rows" not in listed:
        return [hit["ref"] for hit in listed["results"]]
    at = listed["columns"].index("ref")
    return [row[at] for row in listed["rows"]]


@pytest.mark.asyncio
async def test_a_snippet_cuts_each_hit_around_the_literal(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a hit is longer than `snippet_chars`, loses the literal, is not marked
    cut, or names a read that does not return the whole passage it was cut from."""
    me = minted_identity(mint_test_token, "search-snippet")
    async with _client(control_plane_url, me["token"]) as c:
        await _write(c, me, {"docs/rota.md": _passage(1_200, 900)})
        for answer in await _both(c, me, contains=NEEDLE, snippet_chars=300):
            hits = answer["results"]
            assert hits
            for hit in hits:
                assert len(hit["content"]) <= 300 and NEEDLE in hit["content"]
                assert hit["snippet_truncated"] is True
                call = hit["next"]
                assert call["op"] == "knowledge.get"
                span = call["arguments"].get("chars")
                if span is None:  # a hit placed nowhere reads its whole document
                    continue
                whole = await _answer(c, "knowledge.get", me, **call["arguments"])
                assert len(whole["content"]) == span["end"] - span["start"]
                assert hit["content"] in whole["content"]
                assert len(whole["content"]) > len(hit["content"])


@pytest.mark.asyncio
async def test_fields_keep_the_named_fields_and_refuse_an_unknown_one_before_any_leg(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Fails when a projected hit carries a field it was not asked for beyond its address
    and `source_class`, or lacks either, or when an unknown name is served rather than
    refused, or is refused only after a leg read the documents or the memory."""
    me = minted_identity(mint_test_token, "search-fields")
    refused: dict[str, str] = {}
    # The same search with a known name: its statements show the tag finds a leg's reads.
    served: dict[str, str] = {}
    async with _client(control_plane_url, me["token"]) as c:
        await _write(c, me, {"docs/rota.md": _passage(400, 100)})
        for answer in await _both(c, me, fields=["title", "source_link"]):
            assert answer["results"]
            for hit in answer["results"]:
                assert FLOOR - {"next", "_meta"} <= set(hit) <= FLOOR | {"title", "source_link"}
        for op, body in (
            ("knowledge.search", {"namespace_scope": "this"}),
            ("search.query", {"sections": ["knowledge", "memory"]}),
        ):
            refused[op] = f"shaping-{uuid.uuid4().hex[:12]}"
            served[op] = f"shaping-{uuid.uuid4().hex[:12]}"
            r = await _post(c, op, me, refused[op], query=QUERY, fields=["title", "nope"], **body)
            assert r.status_code == 422, r.text
            detail = r.json()["detail"]
            assert (detail["reason"], detail["field"]) == ("unknown_field", "nope")
            r = await _post(c, op, me, served[op], query=QUERY, fields=["title"], **body)
            assert r.status_code == 200, r.text
    ch_client.command("SYSTEM FLUSH LOGS query_log")

    def leg_reads(op: str, request_id: str) -> list[Any]:
        statements = ch_client.query(
            "SELECT tables FROM system.query_log WHERE type = 'QueryFinish'"
            " AND startsWith(log_comment, {tag:String})",
            parameters={"tag": f"{op} {request_id}"},
        ).result_rows
        return [tables for (tables,) in statements if _LEG_TABLES & set(tables)]

    for op in refused:
        assert leg_reads(op, served[op]), (op, "the tag finds no leg read of a served search")
        assert not leg_reads(op, refused[op]), op


@pytest.mark.asyncio
async def test_read_receipts_name_each_passage_of_a_projected_table(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """The transport shapes the hits after it commits their receipts: fails when a
    receipt of a search with `fields` and a table, under a reply budget that holds every
    hit, names another passage than the hit it was served for, or another namespace than
    the one searched."""
    me = minted_identity(mint_test_token, "search-receipts")
    texts = {f"docs/rota-{i}.md": _passage(300 + 40 * i, 50 + 20 * i) for i in range(3)}
    async with _client(control_plane_url, me["token"]) as c:
        await _write(c, me, texts)
        body: dict[str, Any] = {"query": QUERY, "namespace_scope": "this", "top_k": 10}
        whole = await _answer(c, "knowledge.search", me, **body)
        served = sorted(
            (h["source_uri"], h["chunk_idx"], me["namespace"]) for h in whole["results"]
        )
        assert served
        request_id = f"shaping-{uuid.uuid4().hex[:12]}"
        shaped = await _answer(
            c,
            "knowledge.search",
            me,
            request_id,
            **body,
            fields=["title"],
            format="table",
            reply_chars=200_000,
        )
        assert _refs(shaped) == _refs(whole)

    async def receipts() -> list[tuple[str, int, str]]:
        rows = ch_client.query(
            "SELECT item_key, chunk_idx, namespace FROM loom.read_receipts"
            " WHERE org = {org:String} AND request_id = {rid:String} AND kind = 'document'",
            parameters={"org": me["org"], "rid": request_id},
        ).result_rows
        found = sorted((str(uri), int(idx), str(ns)) for uri, idx, ns in rows)
        return found if len(found) >= len(served) else []

    assert await eventually(receipts, description="the receipts land") == served


@pytest.mark.asyncio
async def test_a_table_holds_the_same_hits_in_the_same_order(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a table drops, adds or reorders a hit, or leaves `results` beside its
    rows, over HTTP or in `loom_search`'s structured content over MCP."""
    me = minted_identity(mint_test_token, "search-table")
    # Over MCP loom_search reads the token's home namespace.
    me["token"] = mint_test_token(org=me["org"], namespaces=[me["namespace"]])
    texts = {f"docs/rota-{i}.md": _passage(300 + 40 * i, 50 + 20 * i) for i in range(4)}
    async with _client(control_plane_url, me["token"]) as c:
        await _write(c, me, texts)
        objects = await _both(c, me)
        tables = await _both(c, me, format="table")
        for listed, table in zip(objects, tables, strict=True):
            assert len(_refs(listed)) >= 2
            assert "results" not in table and {"columns", "rows", "constants"} <= set(table)
            assert _refs(table) == _refs(listed)

        async def mcp(**arguments: Any) -> dict[str, Any]:
            r = await c.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "loom_search", "arguments": arguments},
                },
            )
            assert r.status_code == 200, r.text
            result = r.json()["result"]
            assert not result.get("isError"), result
            return dict(result["structuredContent"]["knowledge"])

        asked = {"query": QUERY, "sections": ["knowledge"]}
        listed, table = await mcp(**asked), await mcp(**asked, format="table")
        assert "results" not in table and len(_refs(listed)) >= 2
        assert _refs(table) == _refs(listed)
