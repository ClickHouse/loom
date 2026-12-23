"""An empty-query search against a running server and its ClickHouse. `search.query`
with no word in its query lists the documents its filters keep, newest first, one hit
per document, each matched by the filters alone, and names the order in `applied`: a
tag filter beside `not_linked` lists the closed issues no change fixes. `knowledge.search`
ranks an empty query by relevance unless it is sent `order: "recent"`. A request with
nothing to list by is refused with 422 `ORDER_RECENT_NEEDS_A_WORD`, and so is one that
names only `namespaces`, `sections` or `lifecycle`.

A defect these fail on: an empty query refused under a link filter or served by
relevance, a document answered twice or one a filter leaves out listed, and a field that
names no listing listing the whole namespace.

The links are stored through the store's builder, as an item's derivation stores them
(`_item_links`). Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.integration._item_links import Link, write_links
from tests.integration._resources import letters_id, past_rate_limit_sync, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NO_FIX = {"relations": ["fixes"], "direction": "in"}
CLOSED = ["state:closed"]
# Each issue's state, whether the change fixes it, and its day of the month.
ISSUES = {
    "issues/1.md": ("state:closed", True, 1),
    "issues/2.md": ("state:closed", False, 2),
    "issues/3.md": ("state:open", True, 3),
    "issues/4.md": ("state:closed", False, 4),
    "issues/5.md": ("state:closed", True, 5),
}
CHANGE = "changes/7.md"


@dataclass
class Tracker:
    base: str
    org: str
    ns: str
    token: str

    def post(self, op: str, **body: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.token}"}
        payload = {"org": self.org, "namespace": self.ns, **body}
        return past_rate_limit_sync(
            lambda: httpx.post(f"{self.base}/v1/{op}", json=payload, headers=headers, timeout=60)
        )

    def ok(self, op: str, **body: Any) -> dict[str, Any]:
        r = self.post(op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer = dict(r.json())
        assert "ignored_args" not in answer, answer["ignored_args"]
        return answer


def _uris(section: dict[str, Any]) -> list[str]:
    return [hit["source_uri"] for hit in section["results"]]


def _order_applied(answer: dict[str, Any]) -> list[dict[str, Any]]:
    return [a for a in answer.get("applied") or [] if a.get("field") == "order"]


@pytest.fixture
def tracker(control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any) -> Tracker:
    """A namespace of five issues dated one day apart and a change that fixes three of
    them, read by a token of that namespace alone."""
    org, ns = unique_org("listing"), f"ls-{uuid.uuid4().hex[:8]}"
    writer = mint_test_token(org=org, namespaces=["*"], subject="ls-writer")
    reader = mint_test_token(org=org, namespaces=[ns], subject="ls-reader")
    word = letters_id()
    t = Tracker(control_plane_url, org, ns, writer)
    for uri, (state, _, day) in ISSUES.items():
        t.ok(
            "knowledge.add",
            source_uri=uri,
            title=uri,
            content=f"The {word} issue.",
            tags=[state],
            source_modified_at=f"2026-03-{day:02d}T09:00:00+00:00",
        )
    t.ok(
        "knowledge.add",
        source_uri=CHANGE,
        title=CHANGE,
        content=f"The {word} change.",
        source_modified_at="2026-03-07T09:00:00+00:00",
    )
    fixed = [uri for uri, (_, fixes, _) in ISSUES.items() if fixes]
    write_links(ch_client, org, *(Link(ns, CHANGE, CHANGE, uri) for uri in fixed))
    t.token = reader
    return t


def test_an_empty_query_lists_the_closed_issues_no_change_fixes(tracker: Tracker) -> None:
    """`search.query` with an empty query, a tag filter and `not_linked` lists the closed
    issues with no fix, newest first, each once and matched by the filters alone, and
    names the order it served; the sections that cannot list are skipped and the answer
    stays complete. Without the link filter every closed issue is listed, so the filter
    is what narrows."""
    unfixed = tracker.ok("search.query", query="", tags=CLOSED, not_linked=NO_FIX)
    assert _uris(unfixed["knowledge"]) == ["issues/4.md", "issues/2.md"]
    assert {tuple(h["matched_by"]) for h in unfixed["knowledge"]["results"]} == {("filter",)}
    [order] = _order_applied(unfixed)
    assert (order["served"], order["reason"]) == ("recent", "no_query")
    assert unfixed["coverage"]["complete"] is True
    legs = {leg["leg"]: leg for leg in unfixed["coverage"]["legs"]}
    assert legs["memory"]["state"] == "skipped"
    closed = tracker.ok("search.query", query="", tags=CLOSED)
    assert _uris(closed["knowledge"]) == [
        "issues/5.md",
        "issues/4.md",
        "issues/2.md",
        "issues/1.md",
    ]
    first = tracker.ok("search.query", query="", tags=CLOSED, top_k=2)
    assert _uris(first["knowledge"]) == ["issues/5.md", "issues/4.md"]


def test_knowledge_search_lists_an_empty_query_only_when_sent_recent(tracker: Tracker) -> None:
    """`knowledge.search` with an empty query and a filter keeps relevance when `order`
    is unset, naming no order, and lists newest first, matched by the filters alone,
    when sent `order: "recent"`."""
    ranked = tracker.ok("knowledge.search", query="", tags=CLOSED, top_k=10)
    assert _order_applied(ranked) == []
    assert set(_uris(ranked)) <= {"issues/1.md", "issues/2.md", "issues/4.md", "issues/5.md"}
    listed = tracker.ok(
        "knowledge.search", query="", tags=CLOSED, not_linked=NO_FIX, order="recent", top_k=10
    )
    assert _uris(listed) == ["issues/4.md", "issues/2.md"]
    assert {tuple(h["matched_by"]) for h in listed["results"]} == {("filter",)}


@pytest.mark.parametrize("field", ["", "namespaces", "sections", "lifecycle"])
def test_a_request_with_nothing_to_list_by_is_refused(tracker: Tracker, field: str) -> None:
    """An empty query with no `contains` and no listing filter answers 422
    `ORDER_RECENT_NEEDS_A_WORD`, naming `knowledge.list` and the filters that list, the
    facet and link filters among them; `namespaces`, `sections` and `lifecycle` are no
    such filter."""
    values = {
        "namespaces": [tracker.ns],
        "sections": ["knowledge"],
        "lifecycle": "exclude_archived",
    }
    sent = {field: values[field]} if field else {}
    r = tracker.post("search.query", query="", **sent)
    assert r.status_code == 422, r.text[:400]
    detail = r.json()["detail"]
    assert detail["code"] == "ORDER_RECENT_NEEDS_A_WORD"
    assert detail["list_op"] == "knowledge.list"
    assert {"facets", "linked_to", "not_linked"} <= set(detail["admits"])
