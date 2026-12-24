"""The page store client's search, data-source read and windowed data-source query: the
request bodies, cursor paging, the store's incomplete answers, and one budget draw ahead of
every request. Requests go through `httpx.MockTransport`; every answer is written here."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from server.clients import notion, upstream_draw
from server.core.upstream_budget import BudgetKey
from tests.unit.upstream_budget_fake import FakeBudgets

TOKEN = "ntn_integration_token_for_tests"
DS = "33333333-3333-4333-8333-333333333333"
PAGE = "11111111-1111-4111-8111-111111111111"
KEY = BudgetKey("acme", "source:test", "test", "default")


@pytest.fixture
def sent() -> list[httpx.Request]:
    """Each request the client sent, in order."""
    return []


def _answering(
    monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request], *answers: dict[str, Any]
) -> None:
    left = list(answers)

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=left.pop(0))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(notion, "get_client", lambda: client)


def _body(request: httpx.Request) -> dict[str, Any]:
    return json.loads(request.content)


def _page(page_id: str = PAGE) -> dict[str, Any]:
    return {"object": "page", "id": page_id}


async def test_the_search_pages_through_its_cursor_newest_edit_first(
    monkeypatch: pytest.MonkeyPatch,
    sent: list[httpx.Request],
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
) -> None:
    _answering(
        monkeypatch,
        sent,
        {
            "results": [_page(), {"object": "data_source", "id": DS}],
            "has_more": True,
            "next_cursor": "c-2",
        },
        {
            "results": [_page()],
            "has_more": False,
            "next_cursor": None,
            "request_status": {"type": "incomplete"},
        },
    )
    first = await notion.search(TOKEN, object_type="page")
    second = await notion.search(TOKEN, object_type="page", cursor=first.next_cursor)
    assert (len(first.results), first.next_cursor, first.incomplete) == (1, "c-2", False)
    assert (second.next_cursor, second.incomplete) == ("", True)
    assert [r.url.path for r in sent] == ["/v1/search", "/v1/search"]
    assert _body(sent[0]) == {
        "filter": {"property": "object", "value": "page"},
        "sort": {"timestamp": "last_edited_time", "direction": "descending"},
        "page_size": 100,
    }
    assert _body(sent[1])["start_cursor"] == "c-2"
    assert upstream_budgets.grants(KEY) == 2


async def test_the_search_for_data_sources_keeps_data_sources_alone(
    monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request], draw_scope: upstream_draw.DrawScope
) -> None:
    _answering(
        monkeypatch,
        sent,
        {"results": [_page(), {"object": "data_source", "id": DS}], "has_more": False},
    )
    found = await notion.search(TOKEN, object_type="data_source")
    assert [r["id"] for r in found.results] == [DS]
    assert _body(sent[0])["filter"] == {"property": "object", "value": "data_source"}


async def test_a_data_source_is_read_by_its_id(
    monkeypatch: pytest.MonkeyPatch,
    sent: list[httpx.Request],
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
) -> None:
    _answering(monkeypatch, sent, {"object": "data_source", "id": DS})
    assert (await notion.data_source(TOKEN, DS))["id"] == DS
    assert (sent[0].method, sent[0].url.path) == ("GET", f"/v1/data_sources/{DS}")
    assert upstream_budgets.grants(KEY) == 1
    with pytest.raises(ValueError):
        await notion.data_source(TOKEN, "../pages")


async def test_a_window_query_filters_by_creation_time_one_result_page_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
    sent: list[httpx.Request],
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
) -> None:
    _answering(
        monkeypatch,
        sent,
        {"results": [_page()], "has_more": True, "next_cursor": "c-2"},
        {"results": [_page()], "has_more": False, "request_status": {"type": "incomplete"}},
    )
    bounds = {"created_from": "2025-01-01T00:00:00.000Z", "created_before": "2025-02-01T00:00:00Z"}
    first = await notion.query_window(TOKEN, DS, **bounds)
    assert (len(first.results), first.next_cursor, first.incomplete) == (1, "c-2", False)
    assert len(sent) == 1  # the next page is read only when asked for
    second = await notion.query_window(TOKEN, DS, **bounds, cursor=first.next_cursor)
    assert (second.next_cursor, second.incomplete) == ("", True)
    assert [r.url.path for r in sent] == [f"/v1/data_sources/{DS}/query"] * 2
    assert _body(sent[0]) == {
        "page_size": 100,
        "result_type": "page",
        "sorts": [{"timestamp": "created_time", "direction": "ascending"}],
        "filter": {
            "and": [
                {
                    "timestamp": "created_time",
                    "created_time": {"on_or_after": "2025-01-01T00:00:00.000Z"},
                },
                {"timestamp": "created_time", "created_time": {"before": "2025-02-01T00:00:00Z"}},
            ]
        },
    }
    assert _body(sent[1])["start_cursor"] == "c-2"
    assert upstream_budgets.grants(KEY) == 2


async def test_a_query_of_the_edits_after_a_stamp_sends_its_one_bound_alone(
    monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request], draw_scope: upstream_draw.DrawScope
) -> None:
    _answering(monkeypatch, sent, {"results": [], "has_more": False})
    rows, whole = await notion.query_pages(TOKEN, DS, edited_after="2025-01-01T00:00:00.000Z")
    assert (rows, whole) == ([], True)
    assert _body(sent[0])["filter"] == {
        "timestamp": "last_edited_time",
        "last_edited_time": {"after": "2025-01-01T00:00:00.000Z"},
    }
    assert _body(sent[0])["sorts"] == [{"timestamp": "last_edited_time", "direction": "ascending"}]


async def test_a_window_bound_that_is_no_time_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request], draw_scope: upstream_draw.DrawScope
) -> None:
    _answering(monkeypatch, sent)
    with pytest.raises(ValueError, match="created_time before"):
        await notion.query_window(
            TOKEN, DS, created_from="2025-01-01T00:00:00.000Z", created_before="yesterday"
        )
    assert sent == []
