# ruff: noqa: F811 — the `written` fixture is imported from test_read_receipts and named in signatures
"""Read receipts of the code reads, `knowledge.grep`, `memory.history` and `live.query`:
one row for each item an answer serves, at the revision the answer or its read holds."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any

from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
from server.code.app import read_receipts as code_receipts
from server.knowledge.app import grep
from server.knowledge.store.document_grep import GrepKey, GrepRow
from server.live.api.models import LiveCallResult, LiveQueryOutput
from server.live.app import query
from server.memory.app import read_receipts as rr
from server.memory.domain.read_receipts import (
    CODE_UNIT,
    DOCUMENT,
    MEMORY,
    Item,
    Noted,
    receipts,
    revision_of,
)
from tests.unit.test_read_receipts import (  # noqa: F401 — fixture reuse
    OTHER_SHA,
    SHA,
    _code_unit,
    _live_leg,
    _notes,
    _receipt,
    _receipts,
    _run,
    written,
)


def test_an_answers_hash_is_recorded_where_no_note_of_the_version_holds_one() -> None:
    unit = Item(CODE_UNIT, "n", "u1", 0, sha256=OTHER_SHA)
    assert revision_of(unit, {}) == Noted(0, OTHER_SHA)
    # a note of the version holds the read's own hash, which the answer's does not replace
    assert revision_of(unit, _notes((CODE_UNIT, "n", "u1", Noted(0, SHA)))) == Noted(0, SHA)


def test_a_fanned_out_searchs_unit_is_filed_under_the_namespace_that_served_it() -> None:
    """A search over several namespaces names each unit's namespace; a unit with no id is
    no item, and a hash that is not a content hash is not recorded."""
    out = CodeSearchOutput(
        results=[
            _code_unit(namespace="b", lessons=[]),
            _code_unit(unit_id="", lessons=[]),
            _code_unit(unit_id="u2", body_hash="short", lessons=[]),
        ],
        route="hybrid",
    )
    search = CodeSearchInput(org="o", namespace="a", namespaces=["a", "b"], query="q")
    assert code_receipts.unit_items(search, out) == [
        Item(CODE_UNIT, "b", "u1", 0, sha256=OTHER_SHA),
        Item(CODE_UNIT, "a", "u2", 0),
    ]


def test_a_lesson_its_read_did_not_note_has_no_receipt() -> None:
    """A lesson names its row by key: it takes the revision the lesson read noted, and
    with no note it is not recorded."""
    out = CodeSearchOutput(results=[_code_unit(lessons=[])], route="hybrid")
    out.lessons = [{"memory_key": "k", "namespace": "n", "excerpt": "e", "path": "a.py"}]
    items = code_receipts.unit_items(CodeSearchInput(org="o", namespace="n", query="q"), out)
    assert items[1] == Item(MEMORY, "n", "k")
    assert receipts(items, {}) == [(items[0], Noted(0, OTHER_SHA))]
    noted = _notes((MEMORY, "n", "k", Noted(7, SHA)))
    assert receipts(items, noted)[1] == (Item(MEMORY, "n", "k"), Noted(7, SHA))


def test_the_grep_scan_notes_each_text_it_read_at_its_rows_revision(
    written: list[list[dict[str, Any]]],
) -> None:
    """A hit whose text was read at its row's revision is noted; one read at another
    revision, one whose text was not served and a row that did not hit are not."""
    rows = [
        GrepRow("n", "doc://a", 3, 10, True),
        GrepRow("n", "doc://b", 4, 10, True),
        GrepRow("n", "doc://c", 5, 10, True),
        GrepRow("n", "doc://d", 6, 10, False),
    ]
    texts = {GrepKey("n", "doc://a"): (3, "x"), GrepKey("n", "doc://b"): (9, "x")}

    async def handler(_input: Any) -> Any:
        grep._note_read(rows, texts)

    _run(rr.records_receipts()(handler))
    assert _receipts(written) == [_receipt(DOCUMENT, "n", "doc://a", 3)]


def test_a_history_page_receipts_each_version_it_lists(
    written: list[list[dict[str, Any]]],
) -> None:
    page = SimpleNamespace(rows=[SimpleNamespace(version=9), SimpleNamespace(version=4)])

    async def handler(_input: Any) -> Any:
        return page

    history = SimpleNamespace(org="o", namespace="n", memory_key="k")
    _run(rr.records_receipts(rr.history_items)(handler), history)
    assert _receipts(written) == [_receipt(MEMORY, "n", "k", 9), _receipt(MEMORY, "n", "k", 4)]


def test_live_query_hands_on_the_legs_of_the_calls_its_reply_answers() -> None:
    """A call the reply budget refused served none of what its leg read: its leg leaves
    no receipt."""
    served = _live_leg()
    refused = dataclasses.replace(served, id="c1")
    out = LiveQueryOutput(
        request_id="r",
        calls=[
            LiveCallResult(id="c0", op="n/warehouse/orders_by_region", status="ok"),
            LiveCallResult(
                id="c1",
                op="n/warehouse/orders_by_region",
                status="refused",
                reason="reply_budget_too_small",
            ),
        ],
    )
    assert query._served_legs(out, [served, refused]) == (served,)
