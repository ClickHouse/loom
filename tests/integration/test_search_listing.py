"""An empty-query search against a running server and its ClickHouse, over the issues of
`issues_with_facets_and_fixes`. `search.query` with no word in its query lists the
documents its filters keep, newest first, one hit per document, each matched by the
filters alone, names the order in `applied`, and counts the facets of the whole filter
set: a kind, a facet and a link filter list the closed issues no visible change fixes,
with their count per component. The counts are the same at any `top_k`, on the page a
cursor reads and on the page `knowledge.cut.next` names, and a later page sent with other
facets is refused. A listing pages to its end through `knowledge.cut.next` as
`knowledge.list` lists the same documents, and MCP `loom_search` on the `context`
listing, HTTP and `loom call` list the same refs. `knowledge.search` ranks an empty query
by relevance unless it is sent `order: "recent"`. A request with nothing to list by is
refused with 422 `ORDER_RECENT_NEEDS_A_WORD`, and so is one that names only
`namespaces`, `sections` or `lifecycle`.

A defect these fail on: an empty query refused under a facet or link filter or served by
relevance, a document answered twice or one a filter leaves out listed, counts read from
the page, a cursor continued under other facets, a listing that skips or repeats a
document across pages, a transport that drops a filter, and a field that names no
listing listing the whole namespace.

What a caller may not read, the fix stated where it cannot read and the mirrored issue,
is checked in `test_cross_principal_leakage.py`. Skips without LOOM_BASE_URL and
LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest

from tests.integration._issue_tracker import (
    ISSUE_BASE,
    ISSUE_KIND,
    UNFIXED,
    UNFIXED_COMPONENTS,
    UNFIXED_LISTING,
    IssueWorld,
    Tracker,
    issues_with_facets_and_fixes,
)

pytestmark = pytest.mark.usefixtures("ch_target_required")

CLOSED = {"state": "closed"}


def _uris(section: dict[str, Any]) -> list[str]:
    return [hit["source_uri"] for hit in section["results"]]


def _order_applied(answer: dict[str, Any]) -> list[dict[str, Any]]:
    return [a for a in answer.get("applied") or [] if a.get("field") == "order"]


@pytest.fixture
def world(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> IssueWorld:
    return asyncio.run(
        issues_with_facets_and_fixes(control_plane_url, mint_test_token, ch_client, monkeypatch)
    )


def test_an_empty_query_lists_the_closed_issues_no_change_fixes_with_their_counts(
    world: IssueWorld,
) -> None:
    """`search.query` with an empty query, a kind, `facets` and `not_linked` lists the
    closed issues with no fix, newest first, each once and matched by the filters
    alone, names the order it served, counts their components over the whole filter
    set whatever `top_k`, and skips the sections that cannot apply the filters. Without
    the link filter every closed issue is listed, so the filter is what narrows."""
    t = world.reader
    unfixed = t.ok("search.query", **UNFIXED_LISTING)
    assert _uris(unfixed["knowledge"]) == UNFIXED
    assert {tuple(h["matched_by"]) for h in unfixed["knowledge"]["results"]} == {("filter",)}
    [order] = _order_applied(unfixed)
    assert (order["served"], order["reason"]) == ("recent", "no_query")
    assert unfixed["facet_counts"] == {"component": UNFIXED_COMPONENTS}
    assert unfixed["coverage"]["facet_counts_scope"] == "filters"
    legs = {leg["leg"]: leg for leg in unfixed["coverage"]["legs"]}
    assert (legs["memory"]["state"], legs["memory"]["reason"]) == ("skipped", "filtered_out")
    first = t.ok("search.query", **UNFIXED_LISTING, top_k=1)
    assert _uris(first["knowledge"]) == UNFIXED[:1]
    assert first["facet_counts"] == unfixed["facet_counts"]
    closed = t.ok("search.query", query="", kinds=[ISSUE_KIND], facets=CLOSED, top_k=10)
    assert _uris(closed["knowledge"]) == [ISSUE_BASE + n for n in ("7", "6", "5", "4", "2", "1")]


def test_the_counts_cover_the_filter_set_on_every_page(world: IssueWorld) -> None:
    """A `knowledge.search` listing read one hit a page counts the same components on
    its first page, on the page its cursor reads and at `top_k` 50, and that page
    holds the next issue. The cursor, sent with other facets, is refused with 422
    `CURSOR_FILTERS_CHANGED`: a page is continued only under the facets it was cut for.
    The page a `search.query` listing of one hit names in `knowledge.cut.next` holds the
    next issue and answers the same counts at its top level, as its first page does."""
    t = world.reader
    listing = {**UNFIXED_LISTING, "order": "recent"}
    first = t.ok("knowledge.search", **listing, top_k=1)
    assert _uris(first) == UNFIXED[:1] and first["next_cursor"]
    second = t.ok("knowledge.search", **listing, top_k=1, cursor=first["next_cursor"])
    assert _uris(second) == UNFIXED[1:2]
    every = t.ok("knowledge.search", **listing, top_k=50)
    assert _uris(every) == UNFIXED
    for page in (first, second, every):
        assert page["facet_counts"] == {"component": UNFIXED_COMPONENTS}
    other = {**listing, "facets": {"state": "open"}}
    r = t.post("knowledge.search", **other, top_k=1, cursor=first["next_cursor"])
    assert r.status_code == 422, r.text[:400]
    assert r.json()["detail"]["code"] == "CURSOR_FILTERS_CHANGED"
    unified = t.ok("search.query", **UNFIXED_LISTING, top_k=1)
    follow = unified["knowledge"]["cut"]["next"]
    assert follow["op"] == "search.query"
    page = t.ok("search.query", **follow["arguments"])
    assert _uris(page["knowledge"]) == UNFIXED[1:2]
    assert "facet_counts" not in page["knowledge"]
    assert page["facet_counts"] == {"component": UNFIXED_COMPONENTS}
    assert page["coverage"]["facet_counts_scope"] == "filters"


def test_a_listing_pages_to_its_end_as_knowledge_list_lists_it(world: IssueWorld) -> None:
    """A listing by address prefix and dates, two hits a page, followed through its
    knowledge section's `cut.next` to the end, holds the documents `knowledge.list`
    lists newest first under the same filters, in its order, each once."""
    t = world.reader
    window = {
        "uri_prefix": [ISSUE_BASE],
        "since": "2026-03-02T00:00:00+00:00",
        "until": "2026-03-07T23:59:59+00:00",
    }
    rows = t.ok("knowledge.list", order="recent", limit=50, **window)["rows"]
    listed = [row["source_uri"] for row in rows]
    assert listed == [ISSUE_BASE + n for n in ("7", "6", "5", "4", "3", "2")]
    paged: list[str] = []
    answer = t.ok("search.query", query="", top_k=2, **window)
    for _ in range(len(listed) + 1):
        knowledge = answer["knowledge"]
        page = _uris(knowledge)
        assert len(page) <= 2
        paged += page
        follow = (knowledge.get("cut") or {}).get("next")
        if follow is None:
            break
        assert follow["op"] == "search.query"
        answer = t.ok("search.query", **follow["arguments"])
    else:
        pytest.fail(f"the listing did not end: {paged}")
    assert paged == listed


def _cli(t: Tracker, body: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    from loom import cli

    capsys.readouterr()
    sent = {"org": t.org, "namespace": t.ns, **body}
    code = cli.main(["call", "search.query", "--data", json.dumps(sent), "--server", t.base])
    out, err = capsys.readouterr()
    assert code == 0, err
    return dict(json.loads(out))


def test_mcp_http_and_loom_call_list_the_same_refs(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The listing of the closed issues no change fixes answers the same refs in the
    same order over HTTP, over MCP `loom_search` on the `context` listing and through
    `loom call`."""
    t = world.reader
    over_http = t.ok("search.query", **UNFIXED_LISTING)["knowledge"]
    over_mcp = t.mcp_search(toolset="context", **UNFIXED_LISTING)
    monkeypatch.setenv("LOOM_API_KEY", t.token)
    called = _cli(t, UNFIXED_LISTING, capsys)["knowledge"]
    assert _uris(over_http) == _uris(over_mcp) == _uris(called) == UNFIXED
    assert [h["ref"] for h in over_http["results"]] == [h["ref"] for h in called["results"]]


def test_knowledge_search_lists_an_empty_query_only_when_sent_recent(world: IssueWorld) -> None:
    """`knowledge.search` with an empty query and filters keeps relevance when `order`
    is unset: it names no order and every hit was ranked, none matched by the filters
    alone. Sent `order: "recent"` it lists newest first, matched by the filters alone."""
    t = world.reader
    ranked = t.ok("knowledge.search", query="", kinds=[ISSUE_KIND], facets=CLOSED, top_k=10)
    assert _order_applied(ranked) == []
    assert ranked["results"], "relevance answers the closed issues"
    assert set(_uris(ranked)) <= {ISSUE_BASE + n for n in ("1", "2", "4", "5", "6", "7")}
    for hit in ranked["results"]:
        assert hit["ranked_by"] and hit["matched_by"] != ["filter"], hit
    listing = {**UNFIXED_LISTING, "order": "recent", "top_k": 10}
    listed = t.ok("knowledge.search", **listing)
    assert _uris(listed) == UNFIXED
    assert {tuple(h["matched_by"]) for h in listed["results"]} == {("filter",)}


@pytest.mark.parametrize("field", ["", "namespaces", "sections", "lifecycle"])
def test_a_request_with_nothing_to_list_by_is_refused(world: IssueWorld, field: str) -> None:
    """An empty query with no `contains` and no listing filter answers 422
    `ORDER_RECENT_NEEDS_A_WORD`, naming `knowledge.list` and the filters that list, the
    facet and link filters among them; `namespaces`, `sections` and `lifecycle` are no
    such filter."""
    t = world.reader
    values = {
        "namespaces": [t.ns],
        "sections": ["knowledge"],
        "lifecycle": "exclude_archived",
    }
    sent = {field: values[field]} if field else {}
    r = t.post("search.query", query="", **sent)
    assert r.status_code == 422, r.text[:400]
    detail = r.json()["detail"]
    assert detail["code"] == "ORDER_RECENT_NEEDS_A_WORD"
    assert detail["list_op"] == "knowledge.list"
    assert {"facets", "linked_to", "not_linked"} <= set(detail["admits"])
