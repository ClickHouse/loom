"""A card written by an upgradable model is rewritten by a
pass on another model although the file is unchanged; every other unchanged
card keeps its text. A summary model without its key writes no card, and the
upkeep that needs no model still runs."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.workers.summary import CodeSummaryResult, _summarize_repo, upgradable
from server.settings import settings


def _live(model: str) -> dict:
    return {"summary": "what the file does", "summary_model": model, "inputs_hash": "abc"}


def test_only_listed_models_are_upgraded_and_only_by_another_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_summary_model", "gpt-4o")
    monkeypatch.setattr(settings, "code_summary_upgrade_from_models", "gpt-4o-mini, gpt-3.5-turbo")
    assert upgradable(_live("gpt-4o-mini")) is True
    assert upgradable(_live("gpt-4o")) is False  # already the configured model
    assert upgradable(_live("claude-haiku-4-5")) is False  # not listed
    assert upgradable(_live("")) is False  # a placeholder is not an upgrade, it is a first card
    monkeypatch.setattr(settings, "code_summary_upgrade_from_models", "")
    assert upgradable(_live("gpt-4o-mini")) is False
    monkeypatch.setattr(settings, "code_summary_model", "")
    monkeypatch.setattr(settings, "code_summary_upgrade_from_models", "gpt-4o-mini")
    assert upgradable(_live("gpt-4o-mini")) is False


async def test_a_summary_model_without_its_key_writes_no_card_and_the_upkeep_still_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass carries a card written under another embedder and tombstones the card of a
    changed excluded file, which need no model, then leaves one error and reads no file."""
    from server.code.store.index import CodeRepo, build_row
    from server.llm import client as llm_client

    def card(path: str, embedder: str, **values: str) -> dict[str, Any]:
        return build_row(
            "code_summaries",
            org="o",
            namespace="ns",
            embedding_model=embedder,
            scope_type="file",
            scope_path=path,
            **values,
        )

    active = settings.embedding_model
    live = [
        card("moved.py", active),
        card("vendored.py", active, summary="what it did", inputs_hash="a" * 64),
        card("uncarded.py", active),
    ]
    twin = card("moved.py", "other-embedder", summary="what it does", inputs_hash="b" * 64)
    written: list[dict[str, Any]] = []

    async def insert_rows(_repo: object, _table: str, rows: list[dict[str, Any]]) -> None:
        written.extend(rows)

    unread = AsyncMock(side_effect=AssertionError("no file is chosen or read"))
    hashes = {"moved.py": "b" * 64, "vendored.py": "c" * 64, "uncarded.py": "d" * 64}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_model", "claude-sonnet-5-5")
    monkeypatch.setattr(settings, "llm_fallback_model", "")
    monkeypatch.setattr(settings, "code_summary_model", "gpt-5")
    monkeypatch.setattr(
        "server.observability.budget.namespace_over_cap", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(CodeRepo, "live_file_hashes", AsyncMock(return_value=hashes))
    monkeypatch.setattr(CodeRepo, "live_summary_rows", AsyncMock(return_value=live))
    monkeypatch.setattr(CodeRepo, "live_summary_rows_other_models", AsyncMock(return_value=[twin]))
    monkeypatch.setattr(CodeRepo, "insert_rows", insert_rows)
    monkeypatch.setattr(CodeRepo, "pr_churn_ranked", unread)
    monkeypatch.setattr(CodeRepo, "live_chunks_for_path", unread)
    llm_client.reset()
    result = CodeSummaryResult()
    try:
        await _summarize_repo("o", "ns", result, excluded=lambda path: path == "vendored.py")
    finally:
        llm_client.reset()
    assert result.errors == [
        "ns: the model gpt-5 needs OPENAI_API_KEY, which is not set; nothing was sent"
    ]
    assert (result.cards_written, result.cards_carried, result.twins_tombstoned) == (0, 1, 1)
    carried, *tombstoned = written
    assert (carried["scope_path"], carried["embedding_model"], carried["summary"]) == (
        "moved.py",
        active,
        "what it does",
    )
    assert [(r["scope_path"], r["embedding_model"]) for r in tombstoned] == [
        ("moved.py", "other-embedder"),
        ("vendored.py", active),
    ]
    assert carried["tombstoned_at"] is None and all(r["tombstoned_at"] for r in tombstoned)
