"""`search.query` and `knowledge.search` filtered by source, source kind and creation date,
and a `search.query` with no query word, against a running server and its ClickHouse: a
source filter keeps the documents of the sources it names and skips the sections that hold
none, a source the caller cannot read is refused as one that does not exist, a creation
window leaves out and counts the documents that record no creation time, a listing serves
every document of its source newest first page by page, with and without a reply budget,
and says when the listing changed, a page after a revoked grant serves none of that
namespace's documents, a literal search by date lists the same documents on both ops,
`top_k` past its setting is refused over HTTP and clamped over MCP, and a search by date
serves the options it cannot honour off and names them, over HTTP and MCP.

A source's documents carry `source:<name>`, as its syncs tag them; the source is
registered where the server keeps it (`_sources.put_source`) and synced a minute ago
(`_synced`), so it reads `current` and the coverage can be complete.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually, overrides_adopted
from tests.integration._resources import minted_identity, past_rate_limit, unique_org
from tests.integration._sources import put_source
from tests.integration.test_search_coverage import _synced

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

# The legs a source filter skips, as `search.query` lists them.
_UNSOURCED = ("memory", "profile", "conversations", "tracker")


def _register(ch_client: Any, org: str, namespace: str, name: str, kind: str = "gdrive") -> None:
    """Register the active source `name` of `kind` in `namespace`, synced a minute ago."""
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": namespace,
            "name": name,
            "source_id": str(uuid.uuid4()),
            "kind": kind,
            "config_json": "{}",
            "created_by": "alice",
            "active": True,
        },
    )
    _synced(ch_client, org, name, "ok", timedelta(minutes=1), namespace)


def _client(base: str, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


async def _send(http: httpx.AsyncClient, op: str, body: dict[str, Any]) -> httpx.Response:
    return await past_rate_limit(lambda: http.post(f"/v1/{op}", json=body))


async def _post(http: httpx.AsyncClient, op: str, body: dict[str, Any]) -> dict[str, Any]:
    response = await _send(http, op, body)
    assert response.status_code == 200, response.text[:500]
    return dict(response.json())


async def _mcp(
    http: httpx.AsyncClient, arguments: dict[str, Any], query: str = ""
) -> dict[str, Any]:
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
    return dict(response.json()["result"])


def _entry(uri: str, words: str, day: int | None = None, **fields: Any) -> dict[str, Any]:
    """A document whose text holds `words`, last changed at its source on day `day` of a
    month counted from 2024-01-01 (None: dated by its write)."""
    entry = {"source_uri": uri, "title": f"Title of {uri}", "content": f"{words} in {uri}."}
    if day is not None:
        entry["source_modified_at"] = _day(day)
    return {**entry, **fields}


def _day(n: int) -> str:
    return f"2024-{1 + n // 28:02d}-{1 + n % 28:02d}T09:00:00+00:00"


async def _write(
    http: httpx.AsyncClient, at: dict[str, str], entries: list[dict[str, Any]]
) -> None:
    answer = await _post(http, "knowledge.bulk_add", {**at, "entries": entries})
    assert "ignored_args" not in answer, answer["ignored_args"]


def _uris(section: dict[str, Any]) -> list[str]:
    return [hit["source_uri"] for hit in section.get("results") or []]


def _legs(coverage: dict[str, Any]) -> dict[str, tuple[str, str | None]]:
    return {leg["leg"]: (leg["state"], leg.get("reason")) for leg in coverage["legs"]}


async def _searchable(
    http: httpx.AsyncClient, op: str, body: dict[str, Any], hits: Callable[[Any], list[str]], n: int
) -> dict[str, Any]:
    """The answer to `body` once it holds `n` hits: a write is searchable once its insert
    lands."""

    async def answer() -> dict[str, Any] | None:
        out = await _post(http, op, body)
        return out if len(hits(out)) >= n else None

    return await eventually(answer, max_wait=30, description=f"{n} hits are searchable")


async def test_a_source_filter_keeps_its_documents_and_skips_what_holds_none(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Fails when `sources` serves a document of another source or of none, `kinds` one
    of another kind, a section that holds no source's documents is searched instead of
    skipped `filtered_out`, or the skipped sections leave the answer incomplete."""
    me = minted_identity(mint_test_token, "sources")
    at = {"org": me["org"], "namespace": me["namespace"]}
    _register(ch_client, me["org"], me["namespace"], "alpha", "gdrive")
    _register(ch_client, me["org"], me["namespace"], "beta", "notion")
    words = "quayside crane log"
    async with _client(control_plane_url, me["token"]) as http:
        await _write(
            http,
            at,
            [
                _entry("doc/alpha-1", words, 1, tags=["source:alpha"]),
                _entry("doc/alpha-2", words, 2, tags=["source:alpha"]),
                _entry("doc/beta", words, 3, tags=["source:beta"]),
                _entry("doc/plain", words, 4),
            ],
        )
        await _post(http, "memory.set", {**at, "agent": "a", "memory_key": "quay", "value": words})
        asked = {**at, "query": words, "namespace_scope": "this", "coverage": "full"}
        await _searchable(http, "knowledge.search", asked, _uris, 4)
        out = await _post(http, "search.query", {**asked, "sources": ["alpha"]})
        assert sorted(_uris(out["knowledge"])) == ["doc/alpha-1", "doc/alpha-2"]
        legs = _legs(out["coverage"])
        assert {legs[leg] for leg in _UNSOURCED if leg in legs} == {("skipped", "filtered_out")}
        assert legs["knowledge"] == ("searched", None)
        assert out["coverage"]["complete"] is True, out["coverage"]
        kinds = await _post(http, "knowledge.search", {**asked, "kinds": ["notion"]})
        assert _uris(kinds) == ["doc/beta"]
        both = await _post(
            http, "knowledge.search", {**asked, "sources": ["alpha"], "kinds": ["notion"]}
        )
        assert _uris(both) == []


async def test_an_unknown_and_an_unreadable_source_are_refused_alike(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """A source `secret` sits in a namespace the search does not read. Fails when naming
    it answers otherwise than naming it once its owner removed it, byte for byte over HTTP
    and in the MCP tool text, or when a near miss of a readable source does not name that
    source in the refusal's `nearest`, its message and the MCP tool text."""
    me = minted_identity(mint_test_token, "unknown-source")
    org, ns = me["org"], me["namespace"]
    _register(ch_client, org, ns, "team-wiki")
    secret = {
        "org": org,
        "namespace": f"vault-{uuid.uuid4().hex[:6]}",
        "name": "secret",
        "source_id": str(uuid.uuid4()),
        "kind": "gdrive",
        "config_json": "{}",
        "created_by": "owner",
        "active": True,
    }
    put_source(ch_client, secret)
    body = {"org": org, "namespace": ns, "query": "ledger", "namespace_scope": "this"}
    arguments = {"query": "ledger", "namespace_scope": "this"}
    token = mint_test_token(org=org, namespaces=[ns])
    async with (
        _client(control_plane_url, me["token"]) as http,
        _client(control_plane_url, token) as tool,
    ):

        async def refusals() -> tuple[bytes, str]:
            r = await _send(http, "search.query", {**body, "sources": ["secret"]})
            assert r.status_code == 422, r.text[:300]
            text = await _mcp(tool, {**arguments, "sources": ["secret"]})
            assert text.get("isError") is True, text
            return r.content, text["content"][0]["text"]

        present = await refusals()
        put_source(ch_client, {**secret, "active": False})
        assert await refusals() == present
        assert b"secret" not in present[0].replace(b'"sources"', b"")
        near = await _send(http, "search.query", {**body, "sources": ["team-wik"]})
        assert near.status_code == 422, near.text[:300]
        detail = near.json()["detail"]
        assert (detail["reason"], detail["nearest"]) == ("unknown_source", ["team-wiki"])
        assert "team-wiki" in detail["message"]
        text = await _mcp(tool, {**arguments, "sources": ["team-wik"]})
        assert text.get("isError") is True and "team-wiki" in text["content"][0]["text"]


async def test_a_creation_window_leaves_out_and_counts_undated_documents(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when `date: "created"` keeps a document created before `since` but changed
    after it, keeps one that records no creation time, does not count that one in
    `coverage.trimmed.no_created_at`, or marks the answer incomplete for it."""
    me = minted_identity(mint_test_token, "created")
    at = {"org": me["org"], "namespace": me["namespace"]}
    words = "lantern rota"
    created = {"early": "2024-01-05T09:00:00Z", "late": "2024-02-10T09:00:00Z"}
    async with _client(control_plane_url, me["token"]) as http:
        await _write(
            http,
            at,
            [
                *(
                    _entry(f"doc/{name}", words, 70, metadata={"source_created_at": when})
                    for name, when in created.items()
                ),
                _entry("doc/undated", words, 70),
            ],
        )
        asked = {**at, "query": words, "namespace_scope": "this", "coverage": "full"}
        await _searchable(http, "knowledge.search", asked, _uris, 3)
        window = {**asked, "date": "created", "since": "2024-02-01T00:00:00Z"}
        assert _uris(await _post(http, "knowledge.search", window)) == ["doc/late"]
        out = await _post(http, "search.query", {**window, "sections": ["knowledge"]})
        assert _uris(out["knowledge"]) == ["doc/late"]
        assert out["coverage"]["trimmed"] == {"no_created_at": 1}
        plain = await _post(http, "search.query", {**asked, "sections": ["knowledge"]})
        assert out["coverage"]["complete"] is plain["coverage"]["complete"]


async def _listing(
    http: httpx.AsyncClient, first: dict[str, Any]
) -> tuple[list[list[str]], list[dict[str, Any]]]:
    """The documents of the listing `first` and of each page its continuation names,
    page by page, followed until none is named, and every reply. A reply names one
    continuation: the top-level `cut.next` under a budget cut, else `knowledge.cut.next`."""
    pages, replies = [], []
    out = await _post(http, "search.query", first)
    while True:
        pages.append(_uris(out["knowledge"]))
        replies.append(out)
        top, knowledge = out.get("cut") or {}, out["knowledge"].get("cut") or {}
        assert not (top.get("next") and knowledge.get("next")), "two continuations"
        call = top.get("next") or knowledge.get("next")
        if not call:
            return pages, replies

        async def readable(arguments: dict[str, Any] = call["arguments"]) -> Any:
            # The list is parked by an unwaited insert: a read ahead of its flush is an
            # expired page.
            page = await _post(http, "search.query", arguments)
            return None if page.get("abstain_code") == "page_expired" else page

        out = await eventually(readable, max_wait=30, description="the page is readable")


async def test_an_empty_query_lists_a_source_newest_first_page_by_page(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """35 documents of `alpha` and two of `beta`, listed by `alpha` with no query word at
    `top_k` 10. Fails when the listing serves another source's document, a document out
    of date order or twice, leaves one out, names no continuation while documents
    remain, names one on its last page or two on one reply, or serves a hit without its
    ref, title or date; with no reply budget, or with one that keeps about six hits a
    page."""
    me = minted_identity(mint_test_token, "listing")
    at = {"org": me["org"], "namespace": me["namespace"]}
    _register(ch_client, me["org"], me["namespace"], "alpha")
    _register(ch_client, me["org"], me["namespace"], "beta")
    alpha = [f"doc/alpha-{n:02d}" for n in range(35)]
    entries = [_entry(uri, "tide table", n, tags=["source:alpha"]) for n, uri in enumerate(alpha)]
    entries += [_entry(f"doc/beta-{n}", "tide table", 40 + n, tags=["source:beta"]) for n in (0, 1)]
    newest = alpha[::-1]
    first = {
        **at,
        "query": "",
        "order": "recent",
        "sources": ["alpha"],
        "bodies": "none",
        "namespace_scope": "this",
        "top_k": 10,
    }
    async with _client(control_plane_url, me["token"]) as http:
        await _write(http, at, entries)
        whole = {**at, "query": "tide table", "namespace_scope": "this", "top_k": 50}
        await _searchable(http, "knowledge.search", whole, _uris, 37)
        pages, replies = await _listing(http, first)
        assert [len(page) for page in pages] == [10, 10, 10, 5]
        assert [uri for page in pages for uri in page] == newest
        assert replies[0]["knowledge"]["cut"]["reason"] == "limit"
        assert replies[0]["knowledge"]["cut"]["next"]["arguments"]["page"].startswith("page/")
        assert "cut" not in replies[-1]["knowledge"] and "cut" not in replies[-1]
        hit = replies[0]["knowledge"]["results"][0]
        assert hit["ref"] and hit["title"] == f"Title of {newest[0]}"
        assert hit["source_modified_at"].startswith(_day(34)[:10])
        budget = len(json.dumps(replies[0], separators=(",", ":"))) * 2 // 3
        pages, replies = await _listing(http, {**first, "reply_chars": budget})
        assert [uri for page in pages for uri in page] == newest
        assert len(pages) > 4 and all("cut" not in reply["knowledge"] for reply in replies[:-1])


async def test_a_listing_says_whether_it_changed_since_its_first_page(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Fails when the page of a listing nothing changed under says it changed, or when a
    page read after a document joined its source says it did not."""
    me = minted_identity(mint_test_token, "listing-changed")
    at = {"org": me["org"], "namespace": me["namespace"]}
    _register(ch_client, me["org"], me["namespace"], "alpha")
    first = {**at, "query": "", "sources": ["alpha"], "namespace_scope": "this", "top_k": 1}
    async with _client(control_plane_url, me["token"]) as http:
        await _write(
            http, at, [_entry(f"doc/{n}", "tide", n, tags=["source:alpha"]) for n in range(3)]
        )
        await _searchable(
            http, "search.query", {**first, "top_k": 3}, lambda o: _uris(o["knowledge"]), 3
        )
        # A write time is kept to the second: a write in the second the first page is read
        # counts as a change, so that page is read in a later one.
        await asyncio.sleep(1.1)
        out = await _post(http, "search.query", first)

        async def page(answer: dict[str, Any]) -> dict[str, Any]:
            arguments = answer["knowledge"]["cut"]["next"]["arguments"]

            async def readable() -> Any:
                page = await _post(http, "search.query", arguments)
                return None if page.get("abstain_code") == "page_expired" else page

            return await eventually(readable, max_wait=30, description="the page is readable")

        second = await page(out)
        assert (_uris(second["knowledge"]), second.get("set_changed")) == (["doc/1"], False)
        await _write(http, at, [_entry("doc/new", "tide", 50, tags=["source:alpha"])])
        await _searchable(
            http, "search.query", {**first, "top_k": 4}, lambda o: _uris(o["knowledge"]), 4
        )
        third = await page(second)
        assert (_uris(third["knowledge"]), third.get("set_changed")) == (["doc/0"], True)


async def test_a_listing_page_after_a_revoked_grant_serves_none_of_that_namespace(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """The reader lists by date, at `top_k` 4, its own namespace and one a grant lets it
    read, which holds the four newest documents, under a reply budget that parks the hits
    it cuts. The grant is revoked before the next page. Fails when that page serves a
    document of the revoked namespace, does not count its parked refs
    `changed_since_page`, does not go on with the documents the reader still reads, or
    does not say the listing changed."""
    org, tag = unique_org("listing-grant"), uuid.uuid4().hex[:6]
    home, shared, reader = f"home-{tag}", f"shared-{tag}", f"reader-{tag}"

    def token(subject: str, namespaces: list[str], role: str) -> str:
        return mint_test_token(
            org=org, namespaces=namespaces, roles=[role], subject=subject, is_service_account=False
        )

    grant = {"org": org, "namespace": shared, "subject": reader}
    first = {
        "org": org,
        "namespace": home,
        "query": "tide",
        "order": "recent",
        "namespace_scope": "all_mine",
        "sections": ["knowledge"],
        "bodies": "none",
        "top_k": 4,
    }
    newest = [f"doc/shared-{n}" for n in (3, 2, 1, 0)]
    async with (
        _client(control_plane_url, token("owner", ["*"], "org_admin")) as owner,
        _client(control_plane_url, token(reader, [home], "viewer")) as http,
    ):
        for ns in (home, shared):
            await _post(
                owner, "namespace.register", {"org": org, "namespace": ns, "owner_email": "owner"}
            )
        home_docs = [_entry(f"doc/home-{n}", "tide", n) for n in range(3)]
        await _write(owner, {"org": org, "namespace": home}, home_docs)
        shared_docs = [_entry(f"doc/shared-{n}", "tide", 10 + n) for n in range(4)]
        await _write(owner, {"org": org, "namespace": shared}, shared_docs)
        await _post(owner, "grants.create", {**grant, "role": "viewer"})

        async def listed() -> Any:
            # A write is searchable once its insert lands, and a grant reaches each
            # process at its next read of the grants.
            out = await _post(http, "search.query", first)
            return out if _uris(out["knowledge"]) == newest else None

        full = await eventually(listed, max_wait=30, description="the shared documents list")
        last = json.dumps(full["knowledge"]["results"][-1], separators=(",", ":"))
        budget = len(json.dumps(full, separators=(",", ":"))) - len(last)
        cut = await _post(http, "search.query", {**first, "reply_chars": budget})
        parked = len(newest) - len(_uris(cut["knowledge"]))
        assert parked >= 1 and "cut" not in cut["knowledge"], cut
        await _post(owner, "grants.revoke", grant)

        async def revoked() -> bool:
            body = {"org": org, "namespace": shared, "query": "tide"}
            return (await _send(http, "knowledge.search", body)).status_code == 403

        await eventually(revoked, max_wait=30, description="the revoke is read")
        arguments = {**cut["cut"]["next"]["arguments"], "reply_chars": 200_000}

        async def readable() -> Any:
            page = await _post(http, "search.query", arguments)
            return None if page.get("abstain_code") == "page_expired" else page

        second = await eventually(readable, max_wait=30, description="the page is readable")
    assert second.get("set_changed") is True, second
    assert _uris(second["knowledge"]) == [f"doc/home-{n}" for n in (2, 1, 0)]
    assert (second["coverage"].get("withheld") or {}).get("changed_since_page") == parked
    assert "doc/shared" not in json.dumps(second)


async def test_a_literal_search_by_date_lists_the_same_documents_on_both_ops(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when `search.query` and `knowledge.search` with `contains`, `contains_whole`
    and `order: "recent"` serve other documents or another order, or keep a document that
    holds the identifier only inside a longer one."""
    me = minted_identity(mint_test_token, "literal-recent")
    at = {"org": me["org"], "namespace": me["namespace"]}
    async with _client(control_plane_url, me["token"]) as http:
        await _write(
            http,
            at,
            [
                _entry("doc/old", "rollout of x-ab-12", 1),
                _entry("doc/new", "rollback of x-ab-12", 5),
                _entry("doc/longer", "rollout of x-ab-123", 9),
            ],
        )
        asked = {
            **at,
            "query": "x-ab-12",
            "contains": "x-ab-12",
            "contains_whole": True,
            "order": "recent",
            "namespace_scope": "this",
        }
        found = await _searchable(http, "knowledge.search", asked, _uris, 2)
        query = await _post(http, "search.query", {**asked, "sections": ["knowledge"]})
        assert _uris(found) == _uris(query["knowledge"]) == ["doc/new", "doc/old"]


async def test_a_top_k_past_its_setting_is_refused_over_http_and_clamped_over_mcp(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when `top_k` past `search_top_k_max` is served over HTTP, or refused over MCP
    instead of served at the setting with the clamp named in `applied`, in the structured
    result and in the tool text."""
    me = minted_identity(mint_test_token, "top-k")
    org, ns = me["org"], me["namespace"]
    body = {"org": org, "namespace": ns, "query": "harbour", "top_k": 500}
    token = mint_test_token(org=org, namespaces=[ns])
    async with (
        _client(control_plane_url, me["token"]) as http,
        _client(control_plane_url, token) as tool,
    ):
        r = await _send(http, "search.query", body)
        assert r.status_code == 422, r.text[:300]
        detail = r.json()["detail"]
        assert (detail["reason"], detail["setting"], detail["sent"]) == (
            "limit_exceeded",
            "search_top_k_max",
            500,
        )
        cap = detail["limit"]
        result = await _mcp(tool, {"query": "harbour", "top_k": 500})
        assert not result.get("isError"), result
        clamp = {"field": "top_k", "requested": 500, "served": cap, "setting": "search_top_k_max"}
        applied = result["structuredContent"]["applied"]
        assert any(clamp.items() <= entry.items() for entry in applied), applied
        assert "search_top_k_max" in result["content"][0]["text"]


async def test_a_search_by_date_serves_a_default_reranker_off_and_names_the_mode(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """With a reranker every search uses by default, a `search.query` and a
    `knowledge.search` by date, and a `loom_search` tool call by date, a field its listed
    schema leaves out. Fails when any is refused, an op's answer is not served newest
    first, its documents leg does not report the reranker skipped for the order, or
    `applied` (the tool call's structured result) does not name the lexical mode it was
    served in; or when a search with no word, no `contains` and no filter is served
    instead of refused naming `knowledge.list`."""
    me = minted_identity(mint_test_token, "recent-clamps")
    at = {"org": me["org"], "namespace": me["namespace"]}
    admin = mint_test_token(org=me["org"], roles=["admin"])
    token = mint_test_token(org=me["org"], namespaces=[me["namespace"]])
    setting = {"name": "knowledge_search_rerank_default"}
    async with (
        _client(control_plane_url, me["token"]) as http,
        _client(control_plane_url, admin) as operator,
        _client(control_plane_url, token) as tool,
    ):
        await _write(http, at, [_entry(f"doc/{n}", "harbour pilot", n) for n in (1, 2)])
        asked = {**at, "query": "harbour pilot", "namespace_scope": "this", "order": "recent"}
        await _searchable(http, "knowledge.search", asked, _uris, 2)
        await _post(operator, "admin/settings.set", {**setting, "value": "builtin:cohere"})
        try:
            await overrides_adopted()
            for op, body, hits in (
                ("search.query", {**asked, "sections": ["knowledge"]}, lambda o: o["knowledge"]),
                ("knowledge.search", {**asked, "coverage": "full"}, lambda o: o),
            ):
                out = await _post(http, op, body)
                assert _uris(hits(out)) == ["doc/2", "doc/1"], op
                (leg,) = [leg for leg in out["coverage"]["legs"] if leg["leg"] == "knowledge"]
                assert leg["rerank"]["state"] == "skipped", (op, leg)
                assert leg["rerank"]["reason"] == "order_recent", (op, leg)
                served = {a["field"]: a["served"] for a in out.get("applied") or []}
                assert served.get("search_mode") == "lexical", (op, out.get("applied"))
            arguments = {"query": "harbour pilot", "order": "recent", "sections": ["knowledge"]}
            result = await _mcp(tool, arguments)
            assert not result.get("isError"), result
            structured = result["structuredContent"]
            served = {a["field"]: a["served"] for a in structured.get("applied") or []}
            assert served.get("search_mode") == "lexical", structured.get("applied")
            legs = structured["coverage"]["legs"]
            (leg,) = [leg for leg in legs if leg["leg"] == "knowledge"]
            assert (leg["rerank"]["state"], leg["rerank"]["reason"]) == (
                "skipped",
                "order_recent",
            ), leg
        finally:
            await _post(operator, "admin/settings.set", {**setting, "clear": True})
            await overrides_adopted()
        for op, body in (
            ("search.query", {**at, "query": "? !"}),
            ("knowledge.search", {**at, "query": "? !", "order": "recent"}),
        ):
            r = await _send(http, op, body)
            assert r.status_code == 422, (op, r.text[:300])
            detail = r.json()["detail"]
            assert (detail["code"], detail["list_op"]) == (
                "ORDER_RECENT_NEEDS_A_WORD",
                "knowledge.list",
            )
