"""What a user erasure erases is one sentence: a person receipt and every `erasure.list`
answer carry it in the same bytes as a person export, the list's being the words Erase
data shows for a user erasure, and it shares no words with the receipt's other lines."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.erasure.api.erasure import ErasureListInput, ErasureListOutput, ErasureStatusInput
from server.erasure.app import handlers
from server.erasure.domain.scope_sentences import (
    ADDED_NAMESPACES_LABEL,
    DERIVED_LINE,
    EXPORT_OUTSIDE_SENTENCE,
    HELD_SENTENCE,
    OUTSIDE_LINE,
    SCOPE_SENTENCES,
    SCOPE_TAIL,
    USER_ERASURE_SENTENCE,
)
from tests.unit import speaker_world as sw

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
    Erase data shows before an org admin asks for one."""

    async def no_scope(org: str) -> None:
        return None

    monkeypatch.setattr(handlers, "_list_scope", no_scope)
    out = await handlers.handle_erasure_list(ErasureListInput(org=sw.ORG))
    assert (out.rows, out.user_erasure_sentence) == ([], USER_ERASURE_SENTENCE)
    assert ErasureListOutput(rows=[]).model_dump()["user_erasure_sentence"] == (
        USER_ERASURE_SENTENCE
    )


def test_the_sentence_shares_no_words_with_the_receipts_other_lines() -> None:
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
