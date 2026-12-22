"""The answer a cut stores for its continuation (`server.transport.stored_replies`), of an op
whose call is never replayed (`ReplyShape.resume == STORED`): the cut stores the answer and
names a `next` that reads it on from its position, leaving out what a page does not read;
the call that `next` makes is served the stored answer with no handler run, and is refused
alike for an answer it cannot read; a first page whose answer cannot be stored is cut with
no `next`; and the first page records every item of a stored answer's receipts."""

from __future__ import annotations

import copy
import dataclasses
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.core.read_envelope import ReplyBudget, bind_budget
from server.memory.app import search_pages
from server.operations.registry import OPERATIONS_BY_NAME as BY_NAME
from server.operations.reply_shape import ReplyShape
from server.transport import gates, stored_replies
from server.transport.reply_budget import (
    CUT_NEXT_DROPPED,
    HTTP_MEASURE,
    Fitted,
    ResumeAt,
    fit_answer,
    fit_reply,
)
from tests.unit._search_pages_fakes import PageStore
from tests.unit.principals import principal

ASK = BY_NAME["memory.ask"]
DIGEST = "c" * 32
ARGS = {"org": "acme", "namespace": "docs", "query": "q", "reply_chars": 2_000}


def _answer(n: int = 20) -> dict[str, Any]:
    sources = [{"key": f"k{i:02d}", "content": "x" * 150} for i in range(n)]
    return {"answer": "a" * 200, "sources": sources}


async def _stored() -> str:
    return DIGEST


async def _page(
    payload: dict[str, Any],
    shape: ReplyShape,
    *,
    args: dict[str, Any],
    at: ResumeAt | None = None,
    store: Any = _stored,
) -> Fitted:
    return await fit_reply(
        copy.deepcopy(payload),
        ReplyBudget(2_000, "call"),
        op="memory.ask",
        args=args,
        shape=shape,
        measure=HTTP_MEASURE,
        resume_at=at,
        store=store,
    )


def _next(page: Fitted) -> dict[str, Any] | None:
    nxt = (page.payload.get("cut") or {}).get("next")
    return nxt["arguments"] if nxt is not None else None


async def test_a_cut_of_a_stored_answer_names_a_next_that_reads_it_on():
    """Following the `next` serves each item of the stored answer once, from the stored
    answer every page reads, which the first page alone stores: no page says its set
    changed, and each names the stored answer in `reply_set`."""
    stores: list[str] = []

    async def store() -> str:
        stores.append(DIGEST)
        return DIGEST

    payload = _answer()
    pages = [await _page(payload, ASK.reply_shape, args=ARGS, store=store)]
    while (arguments := _next(pages[-1])) is not None:
        assert arguments["reply_set"] == DIGEST and arguments["query"] == "q"
        at = ResumeAt(arguments["reply_offset"], arguments.get("reply_item_offset", 0), DIGEST)
        pages.append(await _page(payload, ASK.reply_shape, args=arguments, at=at, store=store))
    served = [row["key"] for page in pages for row in page.payload["sources"]]
    assert served == [row["key"] for row in payload["sources"]] and len(pages) >= 3
    assert all(page.payload["answer"] == payload["answer"] for page in pages)
    assert not any(page.payload.get("set_changed") for page in pages)
    assert stores == [DIGEST]


async def test_a_stored_answers_next_leaves_out_what_its_page_does_not_read():
    """The `next` of a call that carries a credential, or the content it checks, leaves it
    out and still validates as the op's call: its page reads the stored answer alone."""
    inspect = BY_NAME["tracker.source.inspect"]
    args = {"org": "acme", "host": "db.example.com", "password": "hunter2", "reply_chars": 600}
    tables = [{"table": f"t{i:03d}", "engine": "MergeTree", "rows": i} for i in range(120)]
    page = await _page({"host": "db.example.com", "tables": tables}, inspect.reply_shape, args=args)
    arguments = _next(page)
    assert arguments is not None and "password" not in arguments
    assert arguments["host"] == "db.example.com" and arguments["reply_set"] == DIGEST
    inspect.input_model.model_validate(arguments)
    check = BY_NAME["skill.check"]
    assert check.reply_shape is not None and check.reply_shape.unsent == ("files",)
    check.input_model.model_validate(
        {"org": "acme", "namespace": "docs", "reply_offset": 3, "reply_set": DIGEST}
    )


async def test_a_first_page_whose_answer_cannot_be_stored_is_cut_with_no_next():
    async def failing() -> str:
        raise RuntimeError("the store is down")

    page = await _page(_answer(), ASK.reply_shape, args=ARGS, store=failing)
    assert page.payload["truncated"] is True and "next" not in page.payload["cut"]
    assert any(CUT_NEXT_DROPPED in note for note in page.payload["degraded"])
    # Fitted with no store at all, it names none either: no page could read it.
    plain = await _page(_answer(), ASK.reply_shape, args=ARGS, store=None)
    assert plain.payload["truncated"] is True and "next" not in plain.payload["cut"]


async def test_the_stored_answer_is_read_back_by_its_caller_alone(monkeypatch):
    """The stored answer holds the handler's answer, never the call's credential, under the
    digest the `next` names; it is read back as the op's output by the caller it was stored
    for, and refused alike for another caller, another op or an unknown digest."""
    store = PageStore()
    monkeypatch.setattr(stored_replies, "get_client", lambda: store)
    op = BY_NAME["code.repo.remote_branches"]
    out = op.output_model(org="acme", repo="acme/app", branches=[{"name": "main", "sha": "a1"}])
    caller, other = principal("viewer", subject="sa:one"), principal("viewer", subject="sa:two")
    sent = op.input_model(org="acme", repo="acme/app", access_token="t0ken")
    digest = await stored_replies.store(op.name, out, sent, caller)
    row = store.inserts[0][1][0]
    assert row["blob_key"] == search_pages.PAGE_PREFIX + digest and len(digest) == 32
    assert "t0ken" not in row["content"] and (row["org"], row["namespace"]) == ("acme", "-")
    continued = op.input_model(org="acme", repo="acme/app", reply_offset=1, reply_set=digest)
    assert await stored_replies.stored_answer(op, continued, caller) == out
    unknown = op.input_model(org="acme", repo="acme/app", reply_offset=1, reply_set="d" * 32)
    refusals = [(op, continued, other), (op, unknown, caller), (ASK, continued, caller)]
    for asked, call, who in refusals:
        with pytest.raises(ValidationError) as refused:
            await stored_replies.stored_answer(asked, call, who)
        assert refused.value.extra["reason"] == stored_replies.NOT_STORED


async def test_a_call_that_continues_a_stored_answer_runs_no_handler(monkeypatch):
    async def handler(_: Any) -> Any:
        raise AssertionError("the handler ran again")

    async def stored(op: Any, call: Any, auth: Any) -> str:
        return f"stored {call.reply_set}"

    op = dataclasses.replace(ASK, handler=handler)
    monkeypatch.setattr(stored_replies, "stored_answer", stored)
    continued = op.input_model(**ARGS, reply_offset=4, reply_set=DIGEST)
    assert await gates.handled(op, None, None, continued, transport="http") == f"stored {DIGEST}"
    with pytest.raises(AssertionError, match="ran again"):
        await gates.handled(op, None, None, op.input_model(**ARGS), transport="http")


async def test_a_stored_cut_records_every_item_of_the_answer_on_its_first_page(monkeypatch):
    """Its later pages run no handler, so they record no receipt: the first page, whose
    `next` reads the stored answer, leaves no item out of the receipts. One whose answer
    could not be stored records the items it holds alone."""

    async def stored(*_: Any) -> str:
        return DIGEST

    async def failing(*_: Any) -> str:
        raise RuntimeError("the store is down")

    call = ASK.input_model(**ARGS)
    for store, whole in ((stored, True), (failing, False)):
        monkeypatch.setattr(stored_replies, "store", store)
        with bind_budget(ReplyBudget(2_000, "call")):
            fitted = await fit_answer(
                ASK, None, _answer(), input_obj=call, auth=None, measure=HTTP_MEASURE
            )
        assert fitted.cut is not None
        assert (fitted.dropped == [] and fitted.kept == {}) is whole, store
