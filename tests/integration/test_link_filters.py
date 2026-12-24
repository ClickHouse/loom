"""Link filters against a running server and its ClickHouse: the closed issues no change
fixes, asked with `not_linked` of `knowledge.search` and `search.query` over HTTP and of
`loom_search` over MCP, each the same documents; `linked_to` reading a relation from its
item's side, by its name and by its inverse; and a relation the namespace does not
register refused before any search.

A defect these fail on: a filter a transport drops or a section ignores, a direction read
from the wrong side, an inverse spelling not flipped, or an unknown relation that filters
nothing instead of refusing.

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
# Each issue's state, and whether the change fixes it.
ISSUES = {
    "issues/1.md": ("state:closed", True),
    "issues/2.md": ("state:closed", False),
    "issues/3.md": ("state:open", True),
}
CHANGE = "changes/7.md"


@dataclass
class Tracker:
    base: str
    org: str
    ns: str
    token: str
    word: str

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

    def mcp_search(self, **arguments: Any) -> dict[str, Any]:
        """The knowledge section of `loom_search` over MCP, which reads the token's
        namespace."""
        r = past_rate_limit_sync(
            lambda: httpx.post(
                f"{self.base}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "loom_search", "arguments": arguments},
                },
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Mcp-Session-Id": uuid.uuid4().hex,
                    "Accept": "application/json, text/event-stream",
                },
                timeout=60,
            )
        )
        assert r.status_code == 200, r.text[:400]
        result = r.json()["result"]
        assert result.get("isError") is not True, result
        return dict(result["structuredContent"]["knowledge"])


def _uris(section: dict[str, Any]) -> set[str]:
    return {hit["source_uri"] for hit in section["results"]}


@pytest.fixture
def tracker(control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any) -> Tracker:
    """A namespace of three issues and a change that fixes two of them, read by a token of
    that namespace alone."""
    org, ns = unique_org("linkfilter"), f"lf-{uuid.uuid4().hex[:8]}"
    writer = mint_test_token(org=org, namespaces=["*"], subject="lf-writer")
    reader = mint_test_token(org=org, namespaces=[ns], subject="lf-reader")
    word = letters_id()
    t = Tracker(control_plane_url, org, ns, writer, word)
    for uri, (state, _) in ISSUES.items():
        t.ok("knowledge.add", source_uri=uri, title=uri, content=f"The {word} issue.", tags=[state])
    t.ok("knowledge.add", source_uri=CHANGE, title=CHANGE, content=f"The {word} change.")
    fixed = [uri for uri, (_, fixes) in ISSUES.items() if fixes]
    write_links(ch_client, org, *(Link(ns, CHANGE, CHANGE, uri) for uri in fixed))
    t.token = reader
    return t


def test_the_closed_issues_no_change_fixes_over_http_and_mcp(tracker: Tracker) -> None:
    """`not_linked` with `fixes` read `in` from each issue's side, beside a tag filter,
    keeps the one closed issue with no fix, alike over `knowledge.search`, the knowledge
    section of `search.query` and `loom_search`; the inverse name read `out` keeps the
    same. Without the filter both closed issues answer, so the filter is what narrows."""
    word = tracker.word
    both = {"issues/1.md", "issues/2.md"}
    assert _uris(tracker.ok("knowledge.search", query=word, tags=CLOSED, top_k=10)) == both
    unfixed = {"issues/2.md"}
    alone = tracker.ok("knowledge.search", query=word, tags=CLOSED, top_k=10, not_linked=NO_FIX)
    assert _uris(alone) == unfixed
    inverse = {"relations": ["fixed_by"], "direction": "out"}
    flipped = tracker.ok("knowledge.search", query=word, tags=CLOSED, top_k=10, not_linked=inverse)
    assert _uris(flipped) == unfixed
    unified = tracker.ok(
        "search.query", query=word, sections=["knowledge"], tags=CLOSED, not_linked=NO_FIX
    )
    assert _uris(unified["knowledge"]) == unfixed
    assert _uris(tracker.mcp_search(query=word, tags=CLOSED, not_linked=NO_FIX)) == unfixed


def test_linked_to_reads_its_relation_from_the_item_side(tracker: Tracker) -> None:
    """`linked_to` the change with `fixes` read `out` keeps the issues it fixes, the
    inverse name read `in` the same, and `fixes` read `in` nothing: no link fixes the
    change. Over MCP the same."""
    word = tracker.word
    fixed = {uri for uri, (_, fixes) in ISSUES.items() if fixes}

    def linked(**linked_to: Any) -> set[str]:
        sent = {"address": CHANGE, **linked_to}
        return _uris(tracker.ok("knowledge.search", query=word, top_k=10, linked_to=sent))

    assert linked(relations=["fixes"], direction="out") == fixed
    assert linked(relations=["fixed_by"], direction="in") == fixed
    assert linked(relations=["fixes"], direction="in") == set()
    over_mcp = tracker.mcp_search(query=word, linked_to={"address": CHANGE, "direction": "out"})
    assert _uris(over_mcp) == fixed


def test_a_relation_the_namespace_does_not_register_is_refused(tracker: Tracker) -> None:
    """A misspelt relation answers 422 `relation_unknown` naming the field that sent it,
    on both ops, and never a search that leaves out nothing."""
    unknown = {"relations": ["fixess"], "direction": "in"}
    for op, extra in (("knowledge.search", {}), ("search.query", {"sections": ["knowledge"]})):
        r = tracker.post(op, query=tracker.word, not_linked=unknown, **extra)
        assert r.status_code == 422, (op, r.text[:400])
        detail = r.json()["detail"]
        assert (detail["reason"], detail["field"]) == ("relation_unknown", "not_linked.relations")
