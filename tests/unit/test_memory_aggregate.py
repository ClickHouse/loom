"""Unit tests for the safety harness around memory.aggregate.

The handler's safety guarantees — identifier regex, agg_func whitelist,
parameterised values — are what stand between this op and SQL injection.
These tests verify each guard fires before the SQL ever reaches CH.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException

from server.memory.api.models_search import MemoryAggregateInput
from server.memory.app import query
from server.memory.app.query import _SAFE_IDENT_RE, _assert_safe_ident
from tests.unit.ch_fake import RecordingCH


def test_safe_ident_regex_accepts_normal_names() -> None:
    for name in ["amount", "user_id", "x", "field_1", "Category"]:
        assert _SAFE_IDENT_RE.fullmatch(name), name


def test_safe_ident_regex_rejects_sql_injection_attempts() -> None:
    for name in [
        "amount; DROP TABLE",
        "amount' OR '1'='1",
        'amount."; --',
        "1_starts_with_digit",
        "with space",
        "",
        "field-with-dash",
    ]:
        assert not _SAFE_IDENT_RE.fullmatch(name), name


@pytest.mark.parametrize("name", ["amount; DROP", "amount\n"])
def test_assert_safe_ident_raises_on_bad_input(name: str) -> None:
    # A pattern ending in `$` passes `amount\n`: `$` matches before a final newline.
    with pytest.raises(HTTPException) as exc:
        _assert_safe_ident(name, "agg_field")
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "INVALID_IDENTIFIER"


def test_assert_safe_ident_passes_on_good_input() -> None:
    _assert_safe_ident("amount", "agg_field")
    _assert_safe_ident("user_id", "group_by")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        {"group_by": ["category\n"]},
        {"agg_func": "sum", "agg_field": "amount\n"},
        {"filter": {"category\n": "food"}},
    ],
)
async def test_a_field_name_with_a_final_newline_is_refused_before_any_sql(
    monkeypatch: pytest.MonkeyPatch, field: dict[str, Any]
) -> None:
    # `$` alone matches before a final newline; the name would land in the SQL with it.
    ch = RecordingCH().install(monkeypatch, "server.memory.app.query")
    with pytest.raises(HTTPException) as exc:
        await query.handle_memory_aggregate(
            MemoryAggregateInput(org="o", namespace="n", agent="a", **field)
        )
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "INVALID_IDENTIFIER"
    assert ch.calls == []


@pytest.mark.parametrize(
    ("classes", "served"),
    [
        (["asserted", "derived"], ""),
        (["asserted", "external"], "external"),
        (["external", "imported"], "imported"),
        (["asserted", ""], "imported"),
    ],
)
async def test_a_group_names_the_strictest_class_of_its_rows(
    monkeypatch: pytest.MonkeyPatch, classes: list[str], served: str
) -> None:
    # A row that names no class counts as copied.
    ch = RecordingCH().install(monkeypatch, "server.memory.app.query")
    ch.on("FROM loom.memory", [{"category_g": "food", "metric": 2, "source_classes": classes}])
    out = await query.handle_memory_aggregate(
        MemoryAggregateInput(org="o", namespace="n", agent="a", group_by=["category"])
    )
    assert "groupUniqArray(source_class) AS source_classes" in ch.calls[0].sql
    assert [(r.group, r.source_class) for r in out.rows] == [({"category": "food"}, served)]
