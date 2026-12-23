"""The offset continuation (`server.transport.reply_budget.fit_reply` with an `offset`
shape): a cut names the replay that reads on, following it until a reply names none serves
every item once and every character of a text or a clipped item once, and a replay is
served from its position with or without a budget."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from server.core.errors import ReplyBudgetTooSmallError
from server.core.read_envelope import ReplyBudget, Units, reply_digest, serve_units
from server.knowledge.api.models_anchors import AnchorOut, AnchorWarningOut
from server.knowledge.api.models_knowledge import KnowledgeOutlineInput, KnowledgeOutlineOutput
from server.knowledge.api.models_source_live import (
    KnowledgeSourceLiveDocument,
    KnowledgeSourceLiveOutput,
)
from server.memory.app import read_receipts as rr
from server.operations.registry import OPERATIONS_BY_NAME as BY_NAME
from server.operations.reply_shape import OFFSET, ReplyShape
from server.settings import Settings
from server.transport.reply_budget import (
    CLIP_MARKER,
    CUT_NEXT_DROPPED,
    DEFAULT_SHAPE,
    HTTP_MEASURE,
    MIN_MARGIN_CHARS,
    Fitted,
    ResumeAt,
    fit_reply,
    resume_point,
)

LEAD = ReplyShape(kind="items", paths=("files",), lead=("content",), resume=OFFSET)
ARGS = {"org": "acme", "namespace": "docs", "reply_chars": None}


def _rows(n: int, size: int = 300) -> list[dict[str, Any]]:
    return [{"key": f"k{i:02d}", "content": "x" * size} for i in range(n)]


async def _page(
    payload: dict[str, Any],
    shape: ReplyShape,
    chars: int | None,
    *,
    args: dict[str, Any] | None = None,
    at: ResumeAt | None = None,
) -> Fitted:
    budget = ReplyBudget(chars, "call") if chars is not None else ReplyBudget()
    return await fit_reply(
        copy.deepcopy(payload),
        budget,
        op="audit.list",
        args=args if args is not None else ARGS,
        shape=shape,
        measure=HTTP_MEASURE,
        resume_at=at,
    )


def _at(arguments: dict[str, Any]) -> ResumeAt:
    return ResumeAt(
        arguments["reply_offset"],
        arguments.get("reply_item_offset", 0),
        arguments.get("reply_set"),
    )


async def _walk(
    payload: dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]],
    shape: ReplyShape,
    chars: int,
    *,
    args: dict[str, Any] = ARGS,
) -> list[Fitted]:
    """Every page of `payload`, or of the answer `payload` gives each call's arguments,
    under `chars`, following each `cut.next` as given from the call `args`."""
    answer = payload if callable(payload) else lambda _: payload
    pages, at = [], None
    for _ in range(100):
        page = await _page(answer(args), shape, chars, args=args, at=at)
        assert HTTP_MEASURE.whole(page.payload) <= chars
        pages.append(page)
        next_call = (page.payload.get("cut") or {}).get("next")
        if next_call is None:
            return pages
        assert next_call["op"] == "audit.list"
        args, at = next_call["arguments"], _at(next_call["arguments"])
    raise AssertionError("the walk did not end")


async def test_following_next_serves_every_item_once_counting_from_the_start():
    rows = _rows(50)
    pages = await _walk({"rows": rows, "total": 50}, DEFAULT_SHAPE, 4_200)
    served = [row["key"] for page in pages for row in page.payload["rows"]]
    assert served == [row["key"] for row in rows]
    offsets = [page.payload["cut"]["next"]["arguments"]["reply_offset"] for page in pages[:-1]]
    kept = [len(page.payload["rows"]) for page in pages]
    assert offsets == [sum(kept[: i + 1]) for i in range(len(offsets))]
    assert 8 <= kept[0] <= 14 and len(pages) >= 4
    assert "cut" not in pages[-1].payload
    # The other arguments ride along as sent, a null one included.
    arguments = pages[0].payload["cut"]["next"]["arguments"]
    assert {k: arguments[k] for k in ARGS} == ARGS and "reply_item_offset" not in arguments


async def test_a_null_the_call_sent_is_sent_again_by_every_next():
    """A null can mean other than its field's default (`namespace.list_ontology` lists
    every status for a null `status`, the accepted entries alone without it): each `next`
    sends it again, so every page reads the list the first page was cut from."""
    rows = [
        {**row, "status": "accepted" if i % 3 else "proposed"} for i, row in enumerate(_rows(30))
    ]

    def listed(args: dict[str, Any]) -> dict[str, Any]:
        status = args.get("status", "accepted")
        return {"rows": [row for row in rows if status is None or row["status"] == status]}

    pages = await _walk(listed, DEFAULT_SHAPE, 4_200, args={**ARGS, "status": None})
    assert len(pages) >= 3
    assert [row["key"] for page in pages for row in page.payload["rows"]] == [
        row["key"] for row in rows
    ]
    assert not any(page.payload.get("set_changed") for page in pages)
    assert all(page.payload["cut"]["next"]["arguments"]["status"] is None for page in pages[:-1])


async def test_a_lead_text_is_served_first_then_the_items():
    payload = {
        "content": "".join(chr(97 + i % 26) for i in range(3_000)),
        "files": [{"path": f"f{i}.md", "text": "y" * 200} for i in range(4)],
    }
    pages = await _walk(payload, LEAD, 1_200)
    assert len(pages) >= 3
    assert "".join(page.payload["content"] for page in pages) == payload["content"]
    files = [file["path"] for page in pages for file in page.payload["files"]]
    assert files == ["f0.md", "f1.md", "f2.md", "f3.md"]
    first = pages[0].payload
    assert first["files"] == [] and first["cut"]["dropped"] == 4
    assert first["cut"]["remaining"] == 3_000 - len(first["content"])


async def test_a_lead_that_leaves_no_room_for_the_first_item_is_served_alone():
    """A page whose lead text fits whole with no room left for its first item, which holds
    no text a cut clips, serves the text alone with every item left out, and the replay
    reads the items from the first."""
    payload = {
        "content": "c" * 1_000,
        "files": [{"path": f"f{i}.md", "sha256": "s" * 400} for i in range(2)],
    }
    pages = await _walk(payload, LEAD, 1_300)
    first = pages[0].payload
    assert first["content"] == payload["content"] and first["files"] == []
    assert first["cut"]["dropped"] == 2 and "clipped" not in first["cut"]
    assert first["cut"]["next"]["arguments"]["reply_offset"] == 1_000
    files = [file["path"] for page in pages for file in page.payload["files"]]
    assert files == ["f0.md", "f1.md"]
    # With no lead text on the page, the item that does not fit is refused, not read again.
    with pytest.raises(ReplyBudgetTooSmallError):
        await _page({"files": payload["files"]}, LEAD, 300)


async def test_an_outline_with_no_headings_pages_the_anchors_of_the_whole_document():
    """A document with no headings holds every anchor at the document level: the outline's
    cut leaves out anchors there, and following `next` serves each once, then the
    warnings."""
    anchors = [
        AnchorOut(
            anchor_key=f"a{i:03d}",
            section="",
            section_key="",
            channel="inline",
            kind="symbol",
            declared=f"acme.billing.invoice_{i}",
            state="fresh",
            tracks=True,
            code_details=True,
            repo_id="acme-app",
            path="acme/billing.py",
            name=f"invoice_{i}",
            start_line=i,
            end_line=i + 5,
            anchored_commit="c" * 40,
            checked_commit="c" * 40,
        )
        for i in range(120)
    ]
    warnings = [AnchorWarningOut(code="bad_syntax", declared=f"`x{i}`") for i in range(3)]
    answer = KnowledgeOutlineOutput(
        found=True,
        source_uri="file:///notes.md",
        document_anchors=anchors,
        anchor_warnings=warnings,
    ).model_dump(mode="json")
    shape = BY_NAME["knowledge.outline"].reply_shape
    assert shape is not None
    pages = await _walk(answer, shape, 8_000)
    assert len(pages) >= 4
    served = [a["anchor_key"] for page in pages for a in page.payload["document_anchors"]]
    assert served == [a.anchor_key for a in anchors]
    assert [w for page in pages for w in page.payload["anchor_warnings"]] == [
        w.model_dump(mode="json") for w in warnings
    ]


async def test_a_skill_revision_that_is_not_published_leads_with_its_unserved_text():
    """A revision that is not published holds its `SKILL.md` in `unserved_content` and
    its files in `unserved_files`: the text leads there, paged by characters, then the
    files, each once."""
    answer = {
        "found": True,
        "content": "",
        "files": [],
        "unserved_content": "".join(chr(97 + i % 26) for i in range(5_000)),
        "unserved_files": [{"path": f"f{i}.md", "text": "y" * 300} for i in range(3)],
    }
    shape = BY_NAME["skill.get"].reply_shape
    assert shape is not None
    pages = await _walk(answer, shape, 1_500)
    assert len(pages) >= 5
    text = "".join(page.payload["unserved_content"] for page in pages)
    assert text == answer["unserved_content"]
    files = [f["path"] for page in pages for f in page.payload["unserved_files"]]
    assert files == ["f0.md", "f1.md", "f2.md"]
    assert all(page.payload["content"] == "" for page in pages)


def test_the_first_lead_that_holds_text_leads():
    shape = ReplyShape(kind="items", paths=("files",), lead=("content", "draft"), resume=OFFSET)
    assert shape.lead_of({"content": "", "draft": "d"}) == "draft"
    assert shape.lead_of({"content": "c", "draft": "d"}) == "content"
    assert shape.lead_of({"content": None, "draft": ""}) is None


async def test_a_clipped_item_is_served_across_pages():
    text = "".join(chr(97 + i % 26) for i in range(20_000))
    pages = await _walk({"rows": [{"key": "a", "content": text}]}, DEFAULT_SHAPE, 5_000)
    assert len(pages) >= 4
    parts = [page.payload["rows"][0]["content"] for page in pages]
    assert all(part.endswith(CLIP_MARKER) for part in parts[:-1])
    assert "".join(part.removesuffix(CLIP_MARKER) for part in parts) == text
    arguments = [page.payload["cut"]["next"]["arguments"] for page in pages[:-1]]
    assert {a["reply_offset"] for a in arguments} == {0}
    assert [a["reply_item_offset"] for a in arguments] == sorted(
        a["reply_item_offset"] for a in arguments
    )


async def test_a_clipped_item_then_the_rest_continue_past_it():
    rows = [{"key": "big", "content": "b" * 6_000}, *_rows(3, 100)]
    pages = await _walk({"rows": rows}, DEFAULT_SHAPE, 2_500)
    whole = [row for page in pages for row in page.payload["rows"]]
    assert [row["key"] for row in whole if row["key"] != "big"] == ["k00", "k01", "k02"]
    big = "".join(row["content"].removesuffix(CLIP_MARKER) for row in whole if row["key"] == "big")
    assert big == rows[0]["content"]


async def test_a_clip_of_no_character_is_refused_rather_than_read_again() -> None:
    """A continuation into a clipped item that served none of its text would name the
    same position again: each budget below the least a refusal names is refused or serves
    a character of the item, and that least serves one."""
    payload = {"rows": [{"key": "a", "content": "x" * 5_000}]}
    with pytest.raises(ReplyBudgetTooSmallError) as small:
        await _page(payload, DEFAULT_SHAPE, 10)
    least = small.value.extra["min_reply_chars"]
    served = []
    for chars in range(least - 2 * MIN_MARGIN_CHARS, least + 1):
        try:
            page = await _page(payload, DEFAULT_SHAPE, chars)
        except ReplyBudgetTooSmallError:
            continue
        served.append(chars)
        assert page.payload["cut"]["next"]["arguments"]["reply_item_offset"] > 0
    assert served[0] > least - 2 * MIN_MARGIN_CHARS and served[-1] == least


@pytest.mark.parametrize("blank", [" ", "\n"], ids=["spaces", "newlines"])
async def test_a_text_of_whitespace_alone_pages_by_characters(blank: str) -> None:
    """A text of whitespace alone holds no non-blank character to keep, and no fence wraps
    it: it pages by characters, each page counting what remains."""
    payload = {"body": blank * 9_000, "title": "t"}
    pages = await _walk(payload, DEFAULT_SHAPE, 2_000)
    assert len(pages) > 1
    assert "".join(page.payload["body"] for page in pages) == payload["body"]
    served = 0
    for page in pages[:-1]:
        served += len(page.payload["body"])
        assert page.payload["cut"]["remaining"] == len(payload["body"]) - served


@pytest.mark.parametrize(
    "body",
    [" " * 5_000 + "x" * 3_000, "a" * 1_000 + " " * 5_000 + "b" * 1_000],
    ids=["leading", "inside"],
)
async def test_a_whitespace_run_longer_than_the_budget_pages_by_characters(body: str) -> None:
    """A run of whitespace longer than the page, leading the text or reached when a page
    ends inside it, is paged by characters, so the walk reads every character."""
    pages = await _walk({"body": body, "title": "t"}, DEFAULT_SHAPE, 2_000)
    assert "".join(page.payload["body"] for page in pages) == body


async def test_a_lead_of_whitespace_alone_is_cut_and_its_items_follow() -> None:
    """A lead text of whitespace alone that overflows its page is cut by characters, and
    the pages after it serve every item."""
    payload = {"content": " " * 5_000, "files": _rows(3)}
    pages = await _walk(payload, LEAD, 1_200)
    assert "".join(page.payload.get("content", "") for page in pages) == payload["content"]
    served = [f["key"] for page in pages for f in page.payload.get("files", [])]
    assert served == ["k00", "k01", "k02"]


async def test_a_large_call_led_by_whitespace_is_refused_for_a_page_it_can_continue() -> None:
    """A replayed range read whose arguments take more than half its page, its text led by
    whitespace: the cut with no `next` that such a call falls back to serves no page of
    the whitespace, which no call could continue, and the refusal the cut with its `next`
    gave is raised; a retry at it is served a page with its `next`."""
    payload = {"body": " " * 300 + "x" * 2_000, "title": "t"}
    args = {**ARGS, "query": "q" * 80}
    with pytest.raises(ReplyBudgetTooSmallError) as refused:
        await _page(payload, DEFAULT_SHAPE, 200, args=args)
    least = refused.value.extra["min_reply_chars"]
    page = await _page(payload, DEFAULT_SHAPE, least, args=args)
    assert page.payload["body"] and payload["body"].startswith(page.payload["body"])
    assert page.payload["cut"]["next"]["arguments"]["reply_offset"] == len(page.payload["body"])
    assert HTTP_MEASURE.whole(page.payload) <= least


async def test_a_large_call_on_whitespace_alone_is_refused_for_a_page_it_can_continue() -> None:
    """A replayed read whose arguments take more than half its page, its text whitespace
    alone: the cut with no `next` that such a call falls back to serves no page of it, and
    the refusal the cut with its `next` gave is raised; a retry at it is served a page
    with its `next`."""
    payload = {"body": " " * 2_000, "title": "t"}
    args = {**ARGS, "query": "q" * 80}
    with pytest.raises(ReplyBudgetTooSmallError) as refused:
        await _page(payload, DEFAULT_SHAPE, 200, args=args)
    least = refused.value.extra["min_reply_chars"]
    page = await _page(payload, DEFAULT_SHAPE, least, args=args)
    assert page.payload["body"] and page.payload["cut"]["next"]
    assert HTTP_MEASURE.whole(page.payload) <= least


async def test_a_text_answer_pages_by_characters():
    payload = {"body": "z" * 9_000, "title": "t"}
    pages = await _walk(payload, DEFAULT_SHAPE, 2_000)
    assert "".join(page.payload["body"] for page in pages) == payload["body"]
    assert all(page.payload["title"] == "t" for page in pages)


async def test_a_nested_text_pages_by_characters():
    """`knowledge.source.live` cuts its document's `text`, nested in the answer: following
    `next` serves each character once, and every page keeps the rest of the document."""
    document = KnowledgeSourceLiveDocument(
        source_id=UUID(int=1),
        resource_id="guide",
        uri="doc://acme/guide",
        source_link=None,
        fetched_at=1_700_000_000,
        title="Guide",
        text="y" * 9_000,
        mime_type="text/plain",
    )
    payload = KnowledgeSourceLiveOutput(status="ok", document=document).model_dump(mode="json")
    shape = BY_NAME["knowledge.source.live"].reply_shape
    assert shape is not None
    pages = await _walk(payload, shape, 2_000)
    assert len(pages) >= 5
    assert "".join(page.payload["document"]["text"] for page in pages) == document.text
    assert all(page.payload["document"]["title"] == "Guide" for page in pages)


async def test_a_tie_for_the_longest_text_goes_to_the_first_field():
    payload = {"first": "a" * 1_000, "second": "b" * 1_000}
    page = await _page(payload, DEFAULT_SHAPE, 1_700)
    assert page.payload["second"] == payload["second"]
    assert 0 < len(page.payload["first"]) < 1_000


async def test_a_replay_whose_answer_changed_is_served_from_its_position_and_says_so():
    rows = _rows(30)
    first = await _page({"rows": rows}, DEFAULT_SHAPE, 4_200)
    arguments = first.payload["cut"]["next"]["arguments"]
    offset = arguments["reply_offset"]
    same = await _page({"rows": rows}, DEFAULT_SHAPE, 4_200, args=arguments, at=_at(arguments))
    assert "set_changed" not in same.payload
    assert same.payload["rows"][0]["key"] == rows[offset]["key"]
    changed_rows = [{**rows[0], "content": "changed"}, *rows[1:]]
    changed = await _page(
        {"rows": changed_rows}, DEFAULT_SHAPE, 4_200, args=arguments, at=_at(arguments)
    )
    assert changed.payload["set_changed"] is True
    assert changed.payload["rows"][0]["key"] == rows[offset]["key"]
    # The next page still names the first page's digest, so it says so too.
    assert changed.payload["cut"]["next"]["arguments"]["reply_set"] == arguments["reply_set"]


async def test_an_age_counted_to_the_call_is_no_change_between_pages():
    """A replay whose items differ only in a field each call counts anew (`per_call`, an
    age in seconds) is served with no `set_changed`; one whose items changed otherwise
    says so."""
    shape = ReplyShape(kind="items", paths=("rows",), resume=OFFSET, per_call=("age_s",))
    rows = [{**row, "age_s": 10.0} for row in _rows(30)]
    first = await _page({"rows": rows}, shape, 4_200)
    arguments = first.payload["cut"]["next"]["arguments"]
    older = [{**row, "age_s": 12.5} for row in rows]
    same = await _page({"rows": older}, shape, 4_200, args=arguments, at=_at(arguments))
    assert "set_changed" not in same.payload and same.payload["rows"][0]["age_s"] == 12.5
    changed = [{**older[0], "content": "changed"}, *older[1:]]
    moved = await _page({"rows": changed}, shape, 4_200, args=arguments, at=_at(arguments))
    assert moved.payload["set_changed"] is True


async def test_a_paired_list_keeps_each_entry_beside_its_item_on_every_page():
    """`knowledge.query`'s `row_ids` holds each row's ids: every page holds the ids of the
    rows it holds, in order, and a replay whose ids alone changed says `set_changed`."""
    shape = BY_NAME["knowledge.query"].reply_shape
    assert shape is not None and shape.paired == (("rows", "row_ids"),)
    rows = [[f"r{i:02d}", "x" * 200] for i in range(30)]
    payload = {"rows": rows, "row_ids": [[i, 100 + i] for i in range(30)], "complete": True}
    pages = await _walk(payload, shape, 2_000)
    assert len(pages) >= 3
    for page in pages:
        assert [ids[0] for ids in page.payload["row_ids"]] == [
            int(row[0][1:]) for row in page.payload["rows"]
        ]
    assert [row for page in pages for row in page.payload["rows"]] == rows
    assert [ids for page in pages for ids in page.payload["row_ids"]] == payload["row_ids"]
    arguments = pages[0].payload["cut"]["next"]["arguments"]
    renumbered = {**payload, "row_ids": [[i, 200 + i] for i in range(30)]}
    moved = await _page(renumbered, shape, 2_000, args=arguments, at=_at(arguments))
    assert moved.payload["set_changed"] is True
    assert moved.payload["row_ids"][0] == [
        arguments["reply_offset"],
        200 + arguments["reply_offset"],
    ]
    # An aggregate's answer holds no ids, and its rows page as any list does.
    totals = await _walk({**payload, "row_ids": []}, shape, 2_000)
    assert [row for page in totals for row in page.payload["rows"]] == rows
    assert all(page.payload["row_ids"] == [] for page in totals)


async def test_an_offset_past_the_end_serves_nothing_and_names_no_next():
    page = await _page({"rows": _rows(5)}, DEFAULT_SHAPE, 4_000, at=ResumeAt(99))
    assert page.payload["rows"] == [] and "cut" not in page.payload


async def test_an_answer_of_an_op_that_answers_anew_is_cut_with_no_next():
    """`memory.ask` is cut where its reply is largest, as a read with no shape is, but its
    cut names no replay: a replay would ask the model and credit the memories again."""
    from server.memory.api.ops_ask import memory_ask

    assert memory_ask.reply_shape is not None
    payload = {"answer": "a" * 200, "sources": _rows(20)}
    page = await _page(payload, memory_ask.reply_shape, 2_000)
    assert page.payload["truncated"] is True and 0 < len(page.payload["sources"]) < 20
    assert page.payload["answer"] == payload["answer"]
    assert "next" not in page.payload["cut"]


async def test_every_page_spends_the_length_of_the_call_on_its_next():
    """A `next` repeats the call's arguments: under the MCP ceiling, a call with a
    20,000-character argument leaves each page what the ceiling holds less that argument."""
    ceiling = Settings.model_fields["mcp_reply_max_chars"].default
    args = {**ARGS, "query": "q" * 20_000}
    page = await _page({"rows": _rows(200)}, DEFAULT_SHAPE, ceiling, args=args)
    assert page.payload["cut"]["next"]["arguments"]["query"] == args["query"]
    assert HTTP_MEASURE.whole({"rows": page.payload["rows"]}) < ceiling - 20_000


async def test_a_call_that_leaves_its_page_no_room_for_its_next_is_cut_with_none():
    """A page with no room for the call's arguments beside an item is cut with no `next`,
    not refused; a page that holds nothing even so is refused for the least budget that
    holds the `next`."""
    args = {**ARGS, "diff": "d" * 3_000}
    payload = {"rows": _rows(60, 100)}
    page = await _page(payload, DEFAULT_SHAPE, 2_500, args=args)
    assert page.payload["truncated"] is True and len(page.payload["rows"]) > 1
    assert page.payload["cut"]["dropped"] == 60 - len(page.payload["rows"])
    assert "next" not in page.payload["cut"]
    with pytest.raises(ReplyBudgetTooSmallError) as small:
        await _page(payload, DEFAULT_SHAPE, 50, args=args)
    least = small.value.extra["min_reply_chars"]
    held = await _page(payload, DEFAULT_SHAPE, least, args=args)
    assert held.payload["cut"]["next"]["arguments"]["diff"] == args["diff"]


async def test_a_pin_is_stored_once_a_reply_is_over_its_budget_and_rides_its_next():
    """An answer that rests on a ranking pins it (`PINNERS`): a cut stores the pin once,
    however many measures the fit takes, and its `next` sends the pin's arguments beside the
    call's own; a reply within its budget stores none."""
    stored: list[str] = []
    handle = "page/0123456789abcdef0123@0"

    async def pin() -> dict[str, Any]:
        stored.append(handle)
        return {"page": handle}

    async def fitted(payload: dict[str, Any]) -> Fitted:
        return await fit_reply(
            payload,
            ReplyBudget(4_200, "call"),
            op="audit.list",
            args=ARGS,
            shape=DEFAULT_SHAPE,
            measure=HTTP_MEASURE,
            pin=pin,
        )

    assert "cut" not in (await fitted({"rows": _rows(3)})).payload and stored == []
    page = await fitted({"rows": _rows(50)})
    assert HTTP_MEASURE.whole(page.payload) <= 4_200 and stored == [handle]
    arguments = page.payload["cut"]["next"]["arguments"]
    assert arguments["page"] == handle and {k: arguments[k] for k in ARGS} == ARGS


async def test_a_pin_that_cannot_be_stored_cuts_with_no_next_and_says_so(caplog):
    """A replay without its pin would rank again: a pin that cannot be stored leaves the
    reply cut with no `next`, logged, and its `degraded` names it."""

    async def refused() -> dict[str, Any]:
        raise RuntimeError("the page store refused the insert")

    with caplog.at_level("WARNING", logger="server.transport.reply_budget"):
        page = await fit_reply(
            {"rows": _rows(50), "degraded": []},
            ReplyBudget(4_200, "call"),
            op="audit.list",
            args=ARGS,
            shape=DEFAULT_SHAPE,
            measure=HTTP_MEASURE,
            pin=refused,
        )
    assert HTTP_MEASURE.whole(page.payload) <= 4_200
    assert page.payload["cut"]["dropped"] > 0 and "next" not in page.payload["cut"]
    assert page.payload["degraded"] == [f"audit.list: {CUT_NEXT_DROPPED} (RuntimeError)"]
    assert "the page store refused the insert" in caplog.text


async def test_a_replay_without_a_budget_is_served_from_its_position_whole():
    rows = _rows(10)
    page = await _page({"rows": rows}, DEFAULT_SHAPE, None, at=ResumeAt(4))
    assert [row["key"] for row in page.payload["rows"]] == [row["key"] for row in rows[4:]]
    assert "cut" not in page.payload and page.cut is None


async def test_a_call_without_a_budget_or_a_position_is_served_as_it_is():
    payload = {"rows": _rows(3)}
    page = await _page(payload, DEFAULT_SHAPE, None)
    assert page.payload == payload and page.kept == {} and page.dropped == []


@pytest.mark.parametrize(
    "fields",
    [
        {"reply_set": "0" * 32},
        {"reply_item_offset": 3},
        {"reply_item_offset": 3, "reply_set": "a" * 32},
    ],
)
def test_the_other_resume_fields_without_reply_offset_are_refused(fields):
    with pytest.raises(ValidationError) as refused:
        KnowledgeOutlineInput(org="acme", namespace="docs", source_uri="a.md", **fields)
    assert "reply_item_offset and reply_set" in str(refused.value)
    KnowledgeOutlineInput(org="acme", namespace="docs", source_uri="a.md", reply_offset=0, **fields)


@pytest.mark.parametrize(
    ("fields", "at"),
    [
        ({}, None),
        ({"reply_offset": 0}, None),
        ({"reply_offset": 0, "reply_set": "a" * 32}, None),
        ({"reply_offset": 3, "reply_set": "a" * 32}, ResumeAt(3, 0, "a" * 32)),
        ({"reply_offset": 0, "reply_item_offset": 5}, ResumeAt(0, 5, None)),
    ],
)
def test_a_call_continues_only_from_a_position_earlier_pages_served(fields, at):
    """Every `next` names a `reply_offset` past 0 or characters into the item there: a
    `reply_offset` of 0 alone continues nothing, so its call is served as a first call."""
    call = KnowledgeOutlineInput(org="acme", namespace="docs", source_uri="a.md", **fields)
    assert resume_point(call) == at


async def test_the_receipts_follow_the_items_a_page_holds():
    rows = _rows(30)
    first = await _page({"rows": rows}, DEFAULT_SHAPE, 4_200)
    k = len(first.payload["rows"])
    assert first.kept == {"rows": (0, k, 30)}
    arguments = first.payload["cut"]["next"]["arguments"]
    second = await _page({"rows": rows}, DEFAULT_SHAPE, 4_200, args=arguments, at=_at(arguments))
    held = [row["key"] for row in second.payload["rows"]]
    start, end, total = second.kept["rows"]
    assert (start, total) == (k, 30) and held == [row["key"] for row in rows[start:end]]
    # The answer's own list, cut as the page holds it: the items the page left out (those
    # the first page served and those it dropped) get no receipt.
    view = rr._kept_view({"rows": rows}, second.kept)
    assert [row["key"] for row in view["rows"]] == held
    assert [row["key"] for row in second.dropped[:k]] == [row["key"] for row in rows[:k]]


async def test_an_item_an_earlier_page_clipped_has_its_receipt_from_that_page():
    rows = [{"key": "big", "content": "b" * 6_000}, *_rows(2, 100)]
    first = await _page({"rows": rows}, DEFAULT_SHAPE, 2_500)
    assert first.kept == {"rows": (0, 1, 3)}
    arguments = first.payload["cut"]["next"]["arguments"]
    second = await _page({"rows": rows}, DEFAULT_SHAPE, 2_500, args=arguments, at=_at(arguments))
    start, end, _ = second.kept["rows"]
    assert start == 1 and end >= 1


def test_the_digest_names_the_field_the_text_and_the_items():
    payload = {"body": "text", "rows": [{"a": 1}]}
    ranges = serve_units(payload, kind="ranges", paths=("body",), lead=None)
    items = serve_units(payload, kind="items", paths=("rows",), lead="body")
    assert ranges == Units("body", "text", []) and items == Units("body", "text", [{"a": 1}])
    assert len(reply_digest(ranges)) == 32 and reply_digest(ranges) != reply_digest(items)
    assert reply_digest(Units("other", "text", [])) != reply_digest(ranges)
    # A field each call counts anew is left out of the items, and no other.
    aged = Units("body", "text", [{"a": 1, "age_s": 3.5}])
    assert reply_digest(aged, ("age_s",)) == reply_digest(items)
    assert reply_digest(aged) != reply_digest(items)
    # A paired list is named with the items, and an answer with none digests as before.
    assert reply_digest(items, (), [[[7]]]) != reply_digest(items, (), [[[8]]])
    assert reply_digest(items, (), []) == reply_digest(items)
