"""The Python SDK's character ranges and pages of `knowledge.get`: `get(chars=,
reply_chars=)` sends each field only when given and returns one page; `get_pages` yields
every page, posting each `cut.next` as given, and stops with `NotAppliedError` on a server
that does not apply a continuation, as a server a release behind answers one; `get_many`
reads several documents to their ends, deferred items and pages alike, into one answer,
and keeps deferred an item no `cut.next` reads."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from loom import Agent, NotAppliedError

DIGEST = "c" * 32


def _run(
    answers: list[dict[str, Any]], call: Callable[[Agent], Any]
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """What `call` returns over a transport that answers `answers` in turn, and each path
    and body it sent."""
    sent: list[tuple[str, dict[str, Any]]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=answers[len(sent) - 1])

    async def run() -> Any:
        agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://loom.test")
        agent.transport._client = httpx.AsyncClient(
            transport=httpx.MockTransport(reply), base_url="http://loom.test"
        )
        try:
            return await call(agent)
        finally:
            await agent.close()

    return asyncio.run(run()), sent


async def _pages(agent: Agent, **asked: Any) -> list[dict[str, Any]]:
    return [page async for page in agent.knowledge.get_pages("a.md", **asked)]


def _page(content: str, offset: int | None) -> dict[str, Any]:
    """A found page; with `offset`, cut, its `cut.next` reading on from there."""
    answer: dict[str, Any] = {"found": True, "source_uri": "a.md", "content": content}
    if offset is not None:
        arguments = {
            "source_uri": "a.md",
            "namespace": "n",
            "chars": {"start": 0, "end": None},
            "reply_chars": 900,
            "reply_offset": offset,
            "reply_set": DIGEST,
        }
        answer["cut"] = {
            "reason": "reply_budget",
            "next": {"op": "knowledge.get", "arguments": arguments},
        }
        answer["truncated"] = True
    return answer


def test_paging_a_collection_uses_its_namespace_throughout() -> None:
    first = _page("start", 5)
    first["cut"]["next"]["arguments"]["namespace"] = "col-team"
    pages, sent = _run([first, _page("end", None)], lambda a: _pages(a, namespace="col-team"))
    assert [page["content"] for page in pages] == ["start", "end"]
    assert [body["namespace"] for _, body in sent] == ["col-team", "col-team"]


def test_get_sends_chars_and_reply_chars_only_when_given() -> None:
    _, sent = _run([_page("abc", None)], lambda a: a.knowledge.get("a.md", chars=(4, 9)))
    ((_, body),) = sent
    assert body["chars"] == {"start": 4, "end": 9} and "reply_chars" not in body
    _, sent = _run(
        [_page("abc", None)],
        lambda a: a.knowledge.get("a.md", chars={"start": 4}, reply_chars=900),
    )
    assert (sent[0][1]["chars"], sent[0][1]["reply_chars"]) == ({"start": 4}, 900)
    # A mapping goes as given: the server names the key it does not know.
    _, sent = _run([_page("abc", None)], lambda a: a.knowledge.get("a.md", chars={"stop": 9}))
    assert sent[0][1]["chars"] == {"stop": 9}
    _, sent = _run([_page("abc", None)], lambda a: a.knowledge.get("a.md"))
    assert not {"chars", "reply_chars", "reply_offset", "reply_set"} & sent[0][1].keys()


def test_get_refuses_chars_with_lines_before_sending() -> None:
    with pytest.raises(ValueError, match="send chars or lines, not both"):
        _run([], lambda a: a.knowledge.get("a.md", chars=(0, 5), lines=(1, 2)))


def test_get_returns_one_page_and_follows_no_cut() -> None:
    out, sent = _run([_page("abc", 3)], lambda a: a.knowledge.get("a.md", reply_chars=900))
    assert out["cut"]["next"]["arguments"]["reply_offset"] == 3 and len(sent) == 1


def test_get_pages_posts_each_cut_next_unchanged_until_none() -> None:
    """Fails when a page is skipped, when a continuation is not posted to the op it names
    with its arguments as given and the call's org, or when the SDK sets `reply_offset`
    itself."""
    answers = [_page("ab", 2), _page("cd", 4), _page("e", None)]
    pages, sent = _run(answers, lambda a: _pages(a, chars=(0, None), reply_chars=900))
    assert pages == answers
    first = sent[0][1]
    assert (first["chars"], first["reply_chars"]) == ({"start": 0, "end": None}, 900)
    assert "reply_offset" not in first and "reply_set" not in first
    for (path, body), before in zip(sent[1:], answers[:-1], strict=True):
        assert path == "/v1/knowledge.get"
        assert body == {"org": "o", **before["cut"]["next"]["arguments"]}


def test_get_pages_yields_a_missing_answer_and_stops() -> None:
    missing = {"found": False, "source_uri": "a.md"}
    pages, sent = _run([missing], _pages)
    assert (pages, len(sent)) == ([missing], 1)


def test_get_pages_raises_when_a_continuation_is_not_applied() -> None:
    """A server a release behind serves page one again for a continuation and names its
    fields in `ignored_args`: fails when the read loops or yields that answer."""
    again = {**_page("ab", None), "ignored_args": ["reply_offset", "reply_set"]}
    with pytest.raises(NotAppliedError) as raised:
        _run([_page("ab", 2), again], lambda a: _pages(a, reply_chars=900))
    assert "reply_offset" in raised.value.fields


def test_get_pages_raises_when_chars_is_not_applied() -> None:
    whole = {**_page("abcdef", None), "ignored_args": ["chars"]}
    with pytest.raises(NotAppliedError) as raised:
        _run([whole], lambda a: _pages(a, chars=(1, 3)))
    assert raised.value.fields == ("chars",)


def _item(uri: str, content: str | None, *, deferred: bool = False) -> dict[str, Any]:
    if deferred:
        return {"found": None, "source_uri": uri, "namespace": "n", "deferred": True}
    found = content is not None
    return {
        "found": found,
        "source_uri": uri,
        "namespace": "n",
        "deferred": False,
        "content": content,
    }


def _items_answer(items: list[dict[str, Any]], rest: list[str] | None = None) -> dict[str, Any]:
    """An answer of several documents; with `rest`, its `cut.next` reads those."""
    answer: dict[str, Any] = {"found": True, "source_uri": "", "items": items, "truncated": False}
    if rest:
        arguments = {
            "namespace": "n",
            "items": [{"source_uri": u} for u in rest],
            "reply_chars": 900,
        }
        answer["cut"] = {
            "reason": "reply_budget",
            "remaining": len(rest),
            "next": {"op": "knowledge.get", "arguments": arguments},
        }
        answer["truncated"] = True
    return answer


def test_get_many_follows_cut_next_until_no_item_is_deferred() -> None:
    """Fails when a deferred item is returned, an item is out of order, a continuation is
    not posted as given with the call's org, or the returned answer still names a cut."""
    answers = [
        _items_answer(
            [_item("a.md", "A"), _item("b.md", None), _item("c.md", None, deferred=True)],
            ["c.md"],
        ),
        _items_answer([_item("c.md", "C")]),
    ]
    out, sent = _run(
        answers,
        lambda a: a.knowledge.get_many(
            [
                {"source_uri": "a.md"},
                {"source_uri": "b.md", "namespace": "m"},
                {"source_uri": "c.md"},
            ],
            reply_chars=900,
            fields=["content"],
        ),
    )
    assert [(i["source_uri"], i["found"], i.get("content")) for i in out["items"]] == [
        ("a.md", True, "A"),
        ("b.md", False, None),
        ("c.md", True, "C"),
    ]
    assert (out["found"], out["truncated"], out["cut"]) == (True, False, None)
    first = sent[0][1]
    assert first["items"][1] == {"source_uri": "b.md", "namespace": "m"}
    assert (first["reply_chars"], first["fields"]) == (900, ["content"])
    assert "source_uri" not in first and "include_superseded" not in first
    assert sent[1] == ("/v1/knowledge.get", {"org": "o", **answers[0]["cut"]["next"]["arguments"]})


def test_get_many_keeps_an_item_deferred_with_no_cut_next() -> None:
    """An answer that defers an item and names no `cut.next` that reads it: the item is
    returned deferred after those read, and the answer says it is truncated, so a caller
    that pairs items with the addresses it named sees every one."""
    deferred = _item("b.md", None, deferred=True)
    cut = {"reason": "reply_budget", "remaining": 1}
    stopped = {**_items_answer([_item("a.md", "A"), deferred]), "truncated": True, "cut": cut}
    out, sent = _run(
        [stopped], lambda a: a.knowledge.get_many([{"source_uri": "a.md"}, {"source_uri": "b.md"}])
    )
    assert [(i["source_uri"], i["deferred"]) for i in out["items"]] == [
        ("a.md", False),
        ("b.md", True),
    ]
    assert (out["found"], out["truncated"], out["cut"]) == (True, True, cut)
    assert len(sent) == 1


def test_get_many_reads_a_paged_item_to_its_end() -> None:
    """A first item longer than the budget comes with its own `cut.next`: its pages are
    read, each continuation posted as given, and returned as one item whose content and
    range span them, complete and with no cut."""
    paged = {**_page("ab", 2), "namespace": "n", "deferred": False}
    paged["range"] = {"char_start": 0, "char_end": 2, "line_start": 1, "line_end": 1}
    paged["hidden_passages"] = [{"start": 0, "end": 1}]
    paged["bidi_controls"] = 1
    second = {
        **_page("cd", 4),
        "range": {"char_start": 2, "char_end": 4, "line_start": 1, "line_end": 2},
    }
    second["hidden_passages"] = [{"start": 1, "end": 2}]
    second["bidi_controls"] = 2
    last = {**_page("e", None), "complete": True, "truncated": False}
    last["range"] = {"char_start": 4, "char_end": 5, "line_start": 2, "line_end": 2}
    answers = [
        _items_answer([paged, _item("b.md", None, deferred=True)], ["b.md"]),
        _items_answer([_item("b.md", "B")]),
        second,
        last,
    ]
    out, sent = _run(
        answers, lambda a: a.knowledge.get_many([{"source_uri": "a.md"}, {"source_uri": "b.md"}])
    )
    whole, other = out["items"]
    assert (whole["content"], whole["complete"], whole.get("cut"), whole["truncated"]) == (
        "abcde",
        True,
        None,
        False,
    )
    # The item's own fields, which a page of one document does not carry, are kept.
    assert (whole["namespace"], whole["deferred"]) == ("n", False)
    assert whole["range"] == {"char_start": 0, "char_end": 5, "line_start": 1, "line_end": 2}
    assert whole["hidden_passages"] == [{"start": 0, "end": 1}, {"start": 3, "end": 4}]
    assert whole["bidi_controls"] == 3
    assert other["content"] == "B"
    assert sent[2][1] == {"org": "o", **paged["cut"]["next"]["arguments"]}
    assert sent[3][1] == {"org": "o", **second["cut"]["next"]["arguments"]}


def test_get_many_joins_only_the_fields_the_pages_carry() -> None:
    """Fails when a joined item carries a field a read of the whole document leaves out:
    `hidden_passages` that `fields` left out of every page, or `bidi_controls` at 0."""
    paged = {**_page("ab", 2), "namespace": "n", "deferred": False}
    out, _ = _run([_items_answer([paged]), _page("c", None)], _many_of_one)
    (whole,) = out["items"]
    assert whole["content"] == "abc"
    assert "hidden_passages" not in whole and "bidi_controls" not in whole


def test_get_many_says_when_an_item_read_two_versions() -> None:
    """A page that read another version of the text than the item's first: the joined
    item says `set_changed` and is not complete, whatever the pages after it say."""
    paged = {**_page("ab", 2), "namespace": "n", "deferred": False}
    changed = {**_page("cd", 4), "set_changed": True, "complete": False}
    last = {**_page("e", None), "complete": False}
    out, _ = _run([_items_answer([paged]), changed, last], _many_of_one)
    (whole,) = out["items"]
    assert (whole["content"], whole["set_changed"], whole["complete"]) == ("abcde", True, False)


def test_get_many_keeps_the_notes_of_every_answer() -> None:
    """Fails when a note of a continuation or of an item's page is dropped, or one is
    repeated."""
    paged = {**_page("ab", 2), "namespace": "n", "deferred": False}
    first = {**_items_answer([paged]), "degraded": ["one"], "ignored_args": ["zz_field"]}
    first["did_you_mean"] = {"zz_field": "fields"}
    last = {**_page("c", None), "degraded": ["two", "one"]}
    out, _ = _run([first, last], _many_of_one)
    assert (out["degraded"], out["ignored_args"]) == (["one", "two"], ["zz_field"])
    assert out["did_you_mean"] == {"zz_field": "fields"}


async def _many_of_one(agent: Agent) -> dict[str, Any]:
    return await agent.knowledge.get_many([{"source_uri": "a.md"}], reply_chars=900)


def test_get_keeps_one_document_or_none() -> None:
    doc = {"found": True, "source_uri": "a.md", "content": "A"}
    out, sent = _run([doc], lambda a: a.knowledge.get("a.md"))
    assert out == doc and "items" not in sent[0][1]
    out, _ = _run([{"found": False, "source_uri": "a.md"}], lambda a: a.knowledge.get("a.md"))
    assert out is None


def test_get_and_get_many_send_fresh_only_when_asked() -> None:
    _, sent = _run([_page("abc", None)], lambda a: a.knowledge.get("a.md", fresh=True))
    assert sent[0][1]["fresh"] is True
    _, sent = _run([_page("abc", None)], lambda a: a.knowledge.get("a.md"))
    assert "fresh" not in sent[0][1]
    _, sent = _run([_page("ab", 2), _page("cd", None)], lambda a: _pages(a, fresh=True))
    assert sent[0][1]["fresh"] is True and "fresh" not in sent[1][1]
    _, sent = _run([_page("abc", None)], _pages)
    assert "fresh" not in sent[0][1]
    _, sent = _run(
        [_items_answer([_item("a.md", "A")])],
        lambda a: a.knowledge.get_many([{"source_uri": "a.md"}], fresh=True),
    )
    assert sent[0][1]["fresh"] is True


def test_get_raises_when_fresh_is_not_applied() -> None:
    """A server a release behind serves the stored copy alone and names `fresh` in
    `ignored_args`."""
    stored = {**_page("abc", None), "ignored_args": ["fresh"]}
    with pytest.raises(NotAppliedError) as raised:
        _run([stored], lambda a: a.knowledge.get("a.md", fresh=True))
    assert raised.value.fields == ("fresh",)


def test_get_many_keeps_the_fresh_read_of_a_paged_items_first_page() -> None:
    """Fails when the joined item drops the first page's `fresh`, which a later page does
    not read again, or takes a later page's."""
    live = {"read_at": "2026-03-01T12:00:00Z", "changed": True, "state": "present"}
    paged = {**_page("ab", 2), "namespace": "n", "deferred": False, "fresh": live}
    last = {**_page("cd", None), "complete": True}
    out, sent = _run(
        [_items_answer([paged]), last],
        lambda a: a.knowledge.get_many([{"source_uri": "a.md"}], fresh=True),
    )
    (whole,) = out["items"]
    assert (whole["content"], whole["fresh"]) == ("abcd", live)
    assert "fresh" not in sent[1][1]
    unread = {**paged, "fresh_unavailable": "no_binding"}
    del unread["fresh"]
    out, _ = _run(
        [_items_answer([unread]), last],
        lambda a: a.knowledge.get_many([{"source_uri": "a.md"}], fresh=True),
    )
    assert out["items"][0]["fresh_unavailable"] == "no_binding" and "fresh" not in out["items"][0]


def test_get_many_with_links_raises_when_the_server_walks_no_graph() -> None:
    """A server that reads several items without walking their links names `links` in
    `ignored_args`: `get_many` raises `NotAppliedError` naming it; a server that walks
    answers the graph."""
    walked = {**_items_answer([_item("a.md", "A")]), "graph": {"nodes": [], "edges": []}}
    out, sent = _run(
        [walked], lambda a: a.knowledge.get_many([{"source_uri": "a.md"}], links={"depth": 2})
    )
    assert out["graph"] == walked["graph"] and sent[0][1]["links"] == {"depth": 2}
    ignored = {**_items_answer([_item("a.md", "A")]), "ignored_args": ["links"]}
    with pytest.raises(NotAppliedError) as caught:
        _run([ignored], lambda a: a.knowledge.get_many([{"source_uri": "a.md"}], links={}))
    assert caught.value.fields == ("links",)
