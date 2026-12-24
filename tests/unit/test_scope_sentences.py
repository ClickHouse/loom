"""What a user erasure erases is one sentence: a person receipt and every `erasure.list`
answer carry it in the same bytes as a person export, the list's being the words Erase
data shows for a user erasure, and no other line of the receipt is in it or holds it.
What a requester reads of the copies a legal hold keeps is one clause, the same on the
dashboard and in `loom reports`."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.erasure.api.erasure import ErasureListInput, ErasureListOutput, ErasureStatusInput
from server.erasure.app import handlers
from server.erasure.domain.scope_sentences import (
    ADDED_NAMESPACES_LABEL,
    DERIVED_LINE,
    EXPORT_OUTSIDE_SENTENCE,
    HELD_SENTENCE,
    HOLD_COPIES_CLAUSE,
    OUTSIDE_LINE,
    SCOPE_SENTENCES,
    SCOPE_TAIL,
    USER_ERASURE_SENTENCE,
)
from tests.unit import speaker_world as sw

_ROOT = Path(__file__).resolve().parents[2]

_AT = datetime(2026, 12, 1, tzinfo=UTC)


def _row(scope_type: str, scope_value: str) -> dict[str, Any]:
    return {
        "id": "00000000-0000-4000-8000-000000000001",
        "org": sw.ORG,
        "scope_type": scope_type,
        "scope_value": scope_value,
        "requester": "ops@example.com",
        "status": "completed",
        "current_step": 99,
        "failure_reason": "",
        "requested_at": _AT,
        "completed_at": _AT,
        "residue_count": 0,
        "verified_at": _AT,
        "residue": "{}",
        "census": "{}",
        "purge": True,
    }


async def _receipt(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> Any:
    async def fetch(*_: Any, **__: Any) -> dict[str, Any]:
        return row

    async def allowed(*_: Any, **__: Any) -> bool:
        return True

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def shows(*_: Any, **__: Any) -> Any:
        return lambda _ns: True

    monkeypatch.setattr(handlers.erasure_ledger, "fetch_request_status", fetch)
    monkeypatch.setattr(handlers, "_authorize_status_read", allowed)
    # The receipt's derived and added rows read stores this test does not hold.
    monkeypatch.setattr(handlers, "_set_derived_fields", nothing)
    monkeypatch.setattr(handlers, "_set_added_fields", nothing)
    monkeypatch.setattr(handlers, "_reader_shows", shows)
    return await handlers.handle_erasure_status(ErasureStatusInput(erasure_id=row["id"]))


async def test_a_person_receipt_carries_the_user_erasure_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _receipt(monkeypatch, _row("speaker", sw.stored(sw.request(namespaces=[sw.NS]))))
    assert out.user_erasure_sentence == USER_ERASURE_SENTENCE
    other = await _receipt(monkeypatch, _row("namespace", sw.NS))
    assert other.user_erasure_sentence is None


async def test_every_list_answer_carries_the_same_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller who reads no erasure still reads what a user erasure erases: the words
    Erase data shows before an org admin asks for one. The model holds no copy of it, so
    an answer of a build that serves none reads as none."""

    async def no_scope(org: str) -> None:
        return None

    monkeypatch.setattr(handlers, "_list_scope", no_scope)
    out = await handlers.handle_erasure_list(ErasureListInput(org=sw.ORG))
    assert (out.rows, out.user_erasure_sentence) == ([], USER_ERASURE_SENTENCE)
    assert ErasureListOutput(rows=[]).user_erasure_sentence is None


def test_the_sentence_names_no_operation_or_field() -> None:
    """The dashboard shows the sentence in a paragraph, a confirmation and a receipt row,
    where a sentence names no operation, API path or query field."""
    assert not re.search(r"`|\berasure\.\w|\bscope_type\b|\buser_id\b", USER_ERASURE_SENTENCE)


def test_no_receipt_line_contains_the_sentence_or_is_contained_in_it() -> None:
    """The receipt's 'not by this erasure' and its words for where no user erasure runs
    stay on person receipts and exports: none of them is in the sentence, nor it in them."""
    others = (
        SCOPE_TAIL,
        DERIVED_LINE,
        HELD_SENTENCE,
        OUTSIDE_LINE,
        ADDED_NAMESPACES_LABEL,
        EXPORT_OUTSIDE_SENTENCE,
        *SCOPE_SENTENCES.values(),
    )
    for line in others:
        assert line.strip() not in USER_ERASURE_SENTENCE
        assert USER_ERASURE_SENTENCE not in line


def test_the_hold_copies_clause_reads_the_same_on_the_dashboard_and_in_loom_reports() -> None:
    """Fails when the requester's line of a request a person erasure resolved says what
    happens to held copies in other words on the dashboard or in `loom reports` than the
    server's clause."""
    from loom import cli_reports

    words = (_ROOT / "frontend/src/lib/reportWords.ts").read_text(encoding="utf-8")
    assert cli_reports.HOLD_COPIES_CLAUSE == HOLD_COPIES_CLAUSE
    assert f'export const HOLD_COPIES_CLAUSE =\n  "{HOLD_COPIES_CLAUSE}";' in words
