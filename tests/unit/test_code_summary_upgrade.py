"""A card written by an upgradable model is rewritten by a
pass on another model although the file is unchanged; every other unchanged
card keeps its text. A summary model without its key writes no card."""

from __future__ import annotations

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


async def test_a_summary_model_without_its_key_reads_nothing_and_leaves_one_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.store.index import CodeRepo
    from server.llm import client as llm_client

    async def under_cap(*_a: object, **_k: object) -> bool:
        return False

    async def unread(*_a: object, **_k: object) -> None:
        raise AssertionError("the pass must not read the repository")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_model", "claude-sonnet-5-5")
    monkeypatch.setattr(settings, "llm_fallback_model", "")
    monkeypatch.setattr(settings, "code_summary_model", "gpt-5")
    monkeypatch.setattr("server.observability.budget.namespace_over_cap", under_cap)
    monkeypatch.setattr(CodeRepo, "live_file_hashes", unread)
    llm_client.reset()
    result = CodeSummaryResult()
    try:
        await _summarize_repo("o", "ns", result, excluded=lambda _path: False)
    finally:
        llm_client.reset()
    assert result.errors == [
        "ns: the model gpt-5 needs OPENAI_API_KEY, which is not set; nothing was sent"
    ]
    assert result.cards_written == 0
