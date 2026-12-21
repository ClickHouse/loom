"""A relevance search cut by its reply budget continues from a parked list of the hits it
left out, against a running server: following `cut.next` until it is absent serves every
hit of the uncut answer once, in its order, and a page runs no search. A hit that changed
or that the caller can no longer read between the call and the page is counted
`changed_since_page`; a page of another caller, or one past its lifetime, is answered
`page_expired`, over HTTP and over MCP.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import auth_on, minted_identity, past_rate_limit, unique_org

pytestmark = [pytest.mark.asyncio]

QUERY = "harbor ledger"
_FILLER = "lantern quartz meadow copper violet summit ember canyon willow "


def _compact(body: Any) -> int:
    return len(json.dumps(body, separators=(",", ":"), ensure_ascii=False))


def _client(base: str, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


async def _post(
    http: httpx.AsyncClient, op: str, body: dict[str, Any], request_id: str = ""
) -> dict[str, Any]:
    headers = {"X-Request-Id": request_id} if request_id else None
    response = await past_rate_limit(lambda: http.post(f"/v1/{op}", json=body, headers=headers))
    assert response.status_code == 200, response.text[:500]
    return dict(response.json())


async def _page(http: httpx.AsyncClient, op: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The page `arguments` names, once it is readable: a cut parks its list by an unwaited
    insert, and a read ahead of its flush finds none."""

    async def served() -> dict[str, Any] | None:
        out = await _post(http, op, arguments)
        return None if out.get("abstain_code") == "page_expired" else out

    return await eventually(served, max_wait=30, description=f"page {arguments['page']}")


async def _documents(http: httpx.AsyncClient, org: str, ns: str, n: int) -> list[str]:
    """`n` documents that a lexical search for QUERY ranks in the order written: each holds
    the query's words fewer times than the one before."""
    uris = []
    for i in range(n):
        uri = f"doc://ledgers/{i:02d}"
        content = f"Harbor ledger {i:02d}. " + "harbor ledger " * (n - i) + _FILLER * 6
        await _post(
            http,
            "knowledge.upsert",
            {
                "org": org,
                "namespace": ns,
                "source_uri": uri,
                "title": f"Ledger {i}",
                "content": content,
            },
        )
        uris.append(uri)
    return uris


def _search(org: str, ns: str, **extra: Any) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": ns,
        "query": QUERY,
        "search_mode": "lexical",
        "namespace_scope": "this",
        "top_k": 30,
        **extra,
    }


async def _found(http: httpx.AsyncClient, body: dict[str, Any], n: int) -> dict[str, Any]:
    """The uncut answer once it holds `n` hits: a write is searchable once its insert
    lands."""

    async def answer() -> dict[str, Any] | None:
        out = await _post(http, "knowledge.search", body)
        return out if len(out["results"]) >= n else None

    return await eventually(answer, max_wait=30, description=f"{n} hits are searchable")


def _budget(full: dict[str, Any], kept: int) -> int:
    """A budget that holds about the first `kept` hits of `full` with a cut's fields."""
    head = {**full, "results": full["results"][:kept]}
    return _compact(head) + 600


async def _pages(
    http: httpx.AsyncClient, op: str, first: dict[str, Any], hits: Callable[[Any], list[Any]]
) -> tuple[list[Any], list[dict[str, Any]]]:
    """The hits of `first` and of every page its continuations name, followed until a
    page names none, and each page's answer."""
    served, answers, body = list(hits(first)), [], first
    while (body.get("cut") or {}).get("next"):
        call = body["cut"]["next"]
        assert call["op"] == op and call["arguments"]["page"].startswith("page/")
        assert "cursor" not in call["arguments"]
        body = await _page(http, op, call["arguments"])
        answers.append(body)
        served += hits(body)
        assert len(answers) < 30, "the pages never end"
    return served, answers


def _uris(hits: list[dict[str, Any]]) -> list[str]:
    return [h["source_uri"] for h in hits]


async def test_a_cut_knowledge_search_continues_until_every_hit_is_served(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Every hit of the uncut answer is served once, in its order, across the cut answer
    and its pages; a page reads the chunks by key under its own tag, ranks nothing, and
    leaves one receipt per hit it serves."""
    me = minted_identity(mint_test_token, "parked-knowledge")
    async with _client(control_plane_url, me["token"]) as http:
        uris = await _documents(http, me["org"], me["namespace"], 20)
        full = await _found(http, _search(me["org"], me["namespace"]), 20)
        assert _uris(full["results"]) == uris and "cut" not in full
        budget = _budget(full, 12)
        cut = await _post(
            http, "knowledge.search", _search(me["org"], me["namespace"], reply_chars=budget)
        )
        assert cut["truncated"] is True and cut["cut"]["reason"] == "reply_budget"
        kept = len(cut["results"])
        assert 0 < kept < 20 and cut["cut"]["dropped"] == 20 - kept
        assert set(cut["cut"]["next"]["arguments"]) == {
            "page",
            "org",
            "namespace",
            "query",
            "reply_chars",
        }
        served, pages = await _pages(http, "knowledge.search", cut, lambda b: b["results"])
        assert _uris(served) == uris
        for page in pages:
            assert _compact(page) <= budget
            assert "abstain_code" not in page and page["coverage"]["complete"] is True

        # One page again, under a request id of its own: what it ran and what it receipted.
        request_id = f"parked-{uuid.uuid4().hex[:12]}"
        page = await _post(
            http, "knowledge.search", cut["cut"]["next"]["arguments"], request_id=request_id
        )
        assert _uris(page["results"]) == uris[kept : kept + len(page["results"])]
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    statements = ch_client.query(
        "SELECT log_comment, tables FROM system.query_log WHERE type = 'QueryFinish'"
        " AND startsWith(log_comment, {tag:String})",
        parameters={"tag": f"knowledge.search {request_id}"},
    ).result_rows
    chunk_reads = [comment for comment, tables in statements if "loom.chunks" in tables]
    assert chunk_reads and all("search.page" in comment for comment in chunk_reads), statements

    async def receipts() -> list[str]:
        rows = ch_client.query(
            "SELECT item_key FROM loom.read_receipts WHERE org = {org:String}"
            " AND request_id = {rid:String} ORDER BY item_key",
            parameters={"org": me["org"], "rid": request_id},
        ).result_rows
        return [str(r[0]) for r in rows] if len(rows) >= len(page["results"]) else []

    assert await eventually(receipts, description="the page's receipts land") == sorted(
        _uris(page["results"])
    )


def _hits(answer: dict[str, Any]) -> list[tuple[str, str]]:
    """The hits of a `search.query` answer by section, in the order it serves them."""
    memory = [("memory", h["memory_key"]) for h in answer["memory"].get("results") or []]
    docs = (answer.get("knowledge") or {}).get("results") or []
    return memory + [("knowledge", h["source_uri"]) for h in docs]


async def test_a_cut_unified_search_continues_in_each_section(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """`search.query`: the memory and document hits a cut left out are served by its
    pages in their sections, each once and in order, and no page runs a section."""
    me = minted_identity(mint_test_token, "parked-unified")
    org, ns = me["org"], me["namespace"]
    async with _client(control_plane_url, me["token"]) as http:
        for i in range(10):
            await _post(
                http,
                "memory.set",
                {
                    "org": org,
                    "namespace": ns,
                    "agent": "a",
                    "memory_key": f"note-{i:02d}",
                    "memory_type": "preference",
                    "value": f"harbor ledger note {i}: " + "harbor ledger " * (10 - i) + _FILLER,
                },
            )
        uris = await _documents(http, org, ns, 10)
        await _found(http, _search(org, ns), 10)
        body = {"org": org, "namespace": ns, "query": QUERY, "top_k": 20, "namespace_scope": "this"}

        answers: list[dict[str, Any]] = []

        async def whole() -> dict[str, Any] | None:
            # The answer once two in a row agree and both sections hold hits.
            out = await _post(http, "search.query", body)
            answers.append(out)
            settled = len(answers) > 1 and _hits(answers[-2]) == _hits(out)
            ready = out["memory"].get("results") and out["knowledge"].get("results")
            return out if settled and ready else None

        full = await eventually(whole, max_wait=30, description="both sections are searchable")
        assert "memory" not in (full.get("cut") or {}) and "cut" not in full["memory"]
        budget = _compact({**full, "knowledge": {"results": []}}) // 2 + 1500
        cut = await _post(http, "search.query", {**body, "reply_chars": budget})
        assert cut["truncated"] is True

        served, pages = await _pages(http, "search.query", cut, _hits)
        assert served == _hits(full) and len(set(served)) == len(served)
        docs = [k for s, k in served if s == "knowledge"]
        assert docs and docs == uris[: len(docs)]
        for page in pages:
            legs = {leg["leg"] for leg in page["coverage"]["legs"]}
            assert legs <= {"memory", "knowledge"}, page["coverage"]
            assert "abstain_code" not in page


async def test_a_hit_changed_or_no_longer_readable_is_counted_and_the_rest_served(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Between the call and its pages one dropped document is written again, one is
    deleted and a mirrored copy's access list stops admitting the caller: none of the three
    is served, `changed_since_page` counts them, and the others are served in order."""
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that checks bearers: an access list admits a person")
    from server.knowledge.domain.access_list import AccessList
    from tests.integration import _mirrored_copy
    from tests.integration._consolidation import process_stores

    org, ns = unique_org("parked-changed"), "ledgers"
    person = f"reader-{uuid.uuid4().hex[:6]}@example.com"
    token = mint_test_token(
        org=org,
        namespaces=[ns],
        roles=["writer"],
        subject=person,
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )
    async with _client(control_plane_url, token) as http:
        uris = await _documents(http, org, ns, 14)
        async with process_stores(control_plane_url):
            copy = await _mirrored_copy.install(
                # Mostly other words: it ranks after every document.
                org,
                ns,
                "harbor ledger copy " + _FILLER * 12,
                AccessList(owner=person),
            )
        # Ranked by meaning: each store scores its own words, so a word match in the mirror
        # does not compare with one in the namespace.
        body = _search(org, ns, search_mode="semantic")
        full = await _found(http, body, 15)
        order = _uris(full["results"])
        assert order == [*uris, copy.public_uri]
        cut = await _post(http, "knowledge.search", {**body, "reply_chars": _budget(full, 6)})
        kept = len(cut["results"])
        assert 0 < kept < 10
        rewritten, deleted = uris[-3], uris[-1]
        await _post(
            http,
            "knowledge.upsert",
            {
                "org": org,
                "namespace": ns,
                "source_uri": rewritten,
                "content": "harbor ledger, rewritten",
            },
        )
        await _post(http, "knowledge.delete", {"org": org, "namespace": ns, "source_uri": deleted})
        async with process_stores(control_plane_url):
            await _mirrored_copy.set_access(copy, AccessList())
        served, pages = await _pages(http, "knowledge.search", cut, lambda b: b["results"])
    gone = {rewritten, deleted, copy.public_uri}
    assert _uris(served) == [uri for uri in order if uri not in gone]
    withheld = sum(
        (p["coverage"].get("withheld") or {}).get("changed_since_page", 0) for p in pages
    )
    assert withheld == 3
    assert "harbor ledger copy" not in json.dumps(pages)
    assert all("abstain_code" not in p for p in pages)


async def test_a_page_of_another_caller_or_past_its_lifetime_answers_page_expired(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """The handle a cut names is no page to another caller of the same namespace, and
    answers as an unknown one, which leaves the page for its own caller; once the page's
    row expires its caller gets the same answer: no hits, `page_expired`, an incomplete
    coverage."""
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that checks bearers: a page is its caller's")
    me = minted_identity(mint_test_token, "parked-expired")
    org, ns = me["org"], me["namespace"]
    other = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="other@loom.test")
    async with _client(control_plane_url, me["token"]) as http:
        await _documents(http, org, ns, 12)
        full = await _found(http, _search(org, ns), 12)
        cut = await _post(http, "knowledge.search", _search(org, ns, reply_chars=_budget(full, 4)))
        arguments = cut["cut"]["next"]["arguments"]
        mine = await _page(http, "knowledge.search", arguments)
        assert mine["results"]
        unknown = {**arguments, "page": "page/0123456789abcdef0123@1"}
        async with _client(control_plane_url, other) as theirs:
            foreign = await _post(theirs, "knowledge.search", arguments)
            missing = await _post(theirs, "knowledge.search", unknown)
        for answer in (foreign, missing):
            assert answer["results"] == [] and answer["abstain_code"] == "page_expired"
            assert answer["coverage"]["complete"] is False
        assert foreign == missing
        again = await _post(http, "knowledge.search", arguments)
        assert _uris(again["results"]) == _uris(mine["results"])

        # The page's row expired: a row of the same key at a later version and a past expiry.
        blob_key = arguments["page"].rpartition("@")[0]
        [row] = ch_client.query(
            "SELECT * FROM loom.context_blobs FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND blob_key = {key:String}",
            parameters={"org": org, "ns": ns, "key": blob_key},
        ).named_results()
        # The list holds the hits' addresses and the call's arguments, none of their text.
        assert "lantern" not in row["content"] and "Ledger " not in row["content"]
        ch_client.insert(
            "loom.context_blobs",
            [[*{**row, "version": row["version"] + 1, "expires_at": row["created_at"]}.values()]],
            column_names=list(row),
        )
        expired = await _post(http, "knowledge.search", arguments)
        assert expired["results"] == [] and expired["abstain_code"] == "page_expired"
        assert expired["coverage"]["complete"] is False
        loom = await _post(
            http,
            "search.query",
            {"org": org, "namespace": ns, "query": QUERY, "page": arguments["page"]},
        )
        assert loom["abstain_code"] == "page_expired" and loom["knowledge"] == {}
        assert loom["coverage"]["complete"] is False


async def _mcp(http: httpx.AsyncClient, arguments: dict[str, Any], query: str = "") -> Any:
    response = await http.post(
        f"/mcp{query}",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_search", "arguments": arguments},
        },
    )
    assert response.status_code == 200, response.text[:500]
    return response.json()["result"]


async def test_over_mcp_a_cut_names_the_page_as_a_tool_call_and_an_expired_page_is_an_error(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    me = minted_identity(mint_test_token, "parked-mcp")
    org, ns = me["org"], me["namespace"]
    # Over MCP loom_search reads the token's home namespace.
    token = mint_test_token(org=org, namespaces=[ns])
    async with _client(control_plane_url, token) as http:
        await _documents(http, org, ns, 12)
        await _found(http, _search(org, ns), 12)
        arguments = {"query": QUERY, "top_k": 20, "sections": ["knowledge"]}
        whole = await _mcp(http, arguments)
        assert not whole.get("isError"), whole
        ranked = _uris(whole["structuredContent"]["knowledge"]["results"])
        assert len(ranked) > 4
        cut = await _mcp(http, arguments, "?reply_chars=4000")
        assert not cut.get("isError"), cut
        call = cut["structuredContent"]["cut"]["next"]
        assert call["tool"] == "loom_search" and call["arguments"]["page"].startswith("page/")
        served = _uris(cut["structuredContent"]["knowledge"]["results"])
        while call:

            async def readable(arguments: dict[str, Any] = call["arguments"]) -> Any:
                # The list is parked by an unwaited insert: a read ahead of its flush is an
                # expired page.
                page = await _mcp(http, arguments, "?reply_chars=4000")
                return None if page.get("isError") else page

            page = await eventually(readable, max_wait=30, description="the page is readable")
            served += _uris(page["structuredContent"]["knowledge"]["results"])
            call = (page["structuredContent"].get("cut") or {}).get("next")
        assert served == ranked

        expired = await _mcp(http, {**arguments, "page": "page/0123456789abcdef0123@3"})
        assert expired["isError"] is True
        assert expired["structuredContent"]["abstain_code"] == "page_expired"
        assert "Run the search again without page" in expired["content"][0]["text"]
