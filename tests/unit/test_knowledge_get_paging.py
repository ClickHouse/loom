"""knowledge.get past its reply budget: each page fits the budget, following each page's
`cut.next` as given reads the span to its end, the pages of a whole read join to the text
byte for byte and only the last says it is complete; a continuation of a changed document
says so; a budget too small for any text is refused with the least that serves a page."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.domain import units
from server.core.errors import ReplyBudgetTooSmallError
from server.core.read_envelope import ReplyBudget, bind_budget
from server.knowledge.api.models_knowledge import (
    CharRange,
    KnowledgeGetInput,
    KnowledgeGetOutput,
    LineRange,
)
from server.knowledge.app import document_reads, source_access
from server.knowledge.store import documents

URI = "docs/handbook.md"
# Text outside ASCII costs 6 characters a code point as the reply is measured.
TEXT = "".join(
    f"Section {n}: the café rota for shift {n} starts at the north gate.\n" for n in range(1, 400)
)
BUDGET = len(TEXT) // 3


def _row(content: str = TEXT, doc_id: str = "22222222-2222-4222-8222-222222222222") -> Any:
    return documents.DocumentRow(
        org="acme",
        namespace="team",
        source_uri=URI,
        doc_id=doc_id,
        content=content,
        title="Handbook",
        version=10,
        revision=3,
        content_sha256="a" * 64,
        ingested_at=datetime(2025, 1, 1, tzinfo=UTC),
    )


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    world: dict[str, Any] = {"own": _row()}

    async def own(org: str, namespace: str, uri: str, **_: Any) -> Any:
        return world["own"] if uri == URI else None

    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(documents, "get_one", AsyncMock(side_effect=own))
    return world


async def _read(budget: int | None, **fields: Any) -> KnowledgeGetOutput:
    """One call, under `budget` as the call's own `reply_chars` sets it."""
    asked = KnowledgeGetInput.model_validate(
        {"org": "acme", "namespace": "team", "source_uri": URI, **fields}
    )
    with bind_budget(ReplyBudget(budget, "call" if budget else None)):
        return await document_reads.handle_knowledge_get(asked)


async def _chain(budget: int, **fields: Any) -> list[KnowledgeGetOutput]:
    """The first page, then each page its predecessor's `cut.next` reads, as given."""
    pages = [await _read(budget, **{"reply_chars": budget, **fields})]
    while pages[-1].cut is not None and pages[-1].cut.next is not None:
        call = pages[-1].cut.next
        assert call.op == "knowledge.get" and len(pages) < 50
        pages.append(await _read(budget, **call.arguments))
    return pages


def _measure(page: KnowledgeGetOutput) -> int:
    return units.reply_chars(page.model_dump(mode="json"))


def _spans(pages: list[KnowledgeGetOutput]) -> Iterator[tuple[int, int]]:
    for page in pages:
        assert page.range is not None
        yield page.range.char_start, page.range.char_end


async def test_a_whole_read_pages_within_its_budget_and_joins_byte_for_byte(
    reads: dict[str, Any],
) -> None:
    pages = await _chain(BUDGET)
    assert len(pages) >= 4  # the escaped text costs more than three budgets
    assert "".join(p.content or "" for p in pages) == TEXT
    assert all(_measure(p) <= BUDGET for p in pages)
    assert [p.complete for p in pages] == [False] * (len(pages) - 1) + [True]
    assert [p.evidence for p in pages][-2:] == ["partial", "complete"]
    spans = list(_spans(pages))
    assert spans[0][0] == 0 and spans[-1][1] == len(TEXT)
    assert all(a[1] == b[0] for a, b in zip(spans, spans[1:], strict=False))
    assert all(p.truncated and p.cut and p.cut.reason == "reply_budget" for p in pages[:-1])
    assert (pages[-1].truncated, pages[-1].cut) == (False, None)
    # Each page's text ends at a line break, as the text allows.
    assert all((p.content or "").endswith("\n") for p in pages)


async def test_a_cut_names_one_continuation_that_replays_the_call(reads: dict[str, Any]) -> None:
    """Fails when a cut page has a top-level `next` beside `cut.next`, or when `cut.next`
    drops the span, the call's `reply_chars` or a field that selects the text."""
    first = await _read(BUDGET, reply_chars=BUDGET, chars=CharRange(start=50))
    assert "next" not in KnowledgeGetOutput.model_fields
    assert first.cut is not None and first.cut.next is not None
    arguments = first.cut.next.arguments
    assert {k: arguments[k] for k in ("source_uri", "namespace", "reply_chars", "chars")} == {
        "source_uri": URI,
        "namespace": "team",
        "reply_chars": BUDGET,
        "chars": {"start": 50, "end": None},
    }
    assert first.range is not None
    assert arguments["reply_offset"] == first.range.char_end - 50
    assert len(arguments["reply_set"]) == 32
    assert first.cut.remaining == len(TEXT) - first.range.char_end


async def test_a_chain_that_starts_past_0_is_never_complete(reads: dict[str, Any]) -> None:
    pages = await _chain(BUDGET, chars=CharRange(start=50))
    assert "".join(p.content or "" for p in pages) == TEXT[50:]
    assert pages[-1].range is not None and pages[-1].range.char_end == len(TEXT)
    assert not any(p.complete for p in pages)


async def test_a_continuation_of_a_changed_document_says_so(reads: dict[str, Any]) -> None:
    first = await _read(BUDGET, reply_chars=BUDGET)
    assert first.cut is not None and first.cut.next is not None and first.set_changed is None
    reads["own"] = _row(TEXT.replace("café", "cafe"), doc_id="33333333-3333-4333-8333-333333333333")
    rest = await _chain(BUDGET, **first.cut.next.arguments)
    assert all(p.set_changed is True and p.complete is False for p in rest)
    assert rest[-1].range is not None and rest[-1].range.char_end == len(TEXT.replace("é", "e"))


async def test_the_continuation_has_one_scheme(reads: dict[str, Any]) -> None:
    fields = KnowledgeGetInput.model_fields
    assert {"reply_offset", "reply_set", "reply_item_offset"} <= fields.keys()
    assert not {"served_from", "served_doc_id"} & fields.keys()


async def test_a_budget_too_small_for_any_text_names_the_least_that_serves(
    reads: dict[str, Any],
) -> None:
    with pytest.raises(ReplyBudgetTooSmallError) as raised:
        await _read(400, reply_chars=400)
    detail = raised.value.extra
    assert (detail["bound_by"], detail["narrow"]) == ("call", ["chars", "lines"])
    least = detail["min_reply_chars"]
    page = await _read(least, reply_chars=least)
    assert page.content and page.cut is not None and _measure(page) <= least


async def test_ten_thousand_lines_are_served_a_page_at_a_time(reads: dict[str, Any]) -> None:
    reads["own"] = _row("".join(f"line {n}\n" for n in range(1, 12_001)))
    first = await _read(48_000, reply_chars=48_000, lines=LineRange(start=1, end=10_000))
    assert first.cut is not None and first.cut.next is not None and _measure(first) <= 48_000
    assert first.range is not None and first.range.line_start == 1
    assert (first.content or "").endswith(f"\nline {first.range.line_end}\n")
    pages = await _chain(48_000, lines=LineRange(start=1, end=10_000))
    served = "".join(p.content or "" for p in pages)
    assert served == "\n".join(f"line {n}" for n in range(1, 10_001))
    assert pages[-1].range is not None and pages[-1].range.line_end == 10_000


async def test_with_no_budget_a_read_is_never_cut(reads: dict[str, Any]) -> None:
    out = await _read(None)
    assert (out.content, out.truncated, out.cut, out.complete) == (TEXT, False, None, True)
