"""`namespace.get` says whether the namespace is restricted.

The dashboard hides settings that `namespace.register` would refuse; for a restricted
row it can only do that if it knows the row is restricted. The word rides the found
branch only — the transport's restricted gate has already admitted the caller to the
row — and a miss answers no classification.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.api.models import NamespaceGetInput, NamespaceGetOutput
from server.identity.app import namespace as ns_handler
from tests.unit.namespace_get_fake import registry_row, wire_namespace_get


async def _get(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None) -> NamespaceGetOutput:
    ch = wire_namespace_get(monkeypatch, row)
    out = await ns_handler.handle_namespace_get(NamespaceGetInput(org="o", namespace="n"))
    assert "toString(classification) AS classification" in ch.sql
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["standard", "restricted"])
async def test_the_row_classification_reaches_the_output(
    monkeypatch: pytest.MonkeyPatch, word: str
) -> None:
    out = await _get(monkeypatch, registry_row(word))
    assert out.found is True
    assert out.classification == word


@pytest.mark.asyncio
async def test_a_missing_namespace_says_nothing_about_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _get(monkeypatch, None)
    assert out.found is False
    assert out.classification is None
    assert out.model_dump(exclude_none=True) == {
        "found": False,
        "namespace": "n",
        "conversation_logging_set_at": 0,
        "logging_never_set": False,
        "own": False,
        "own_with_personal_token": False,
        "completes_registration": False,
        "document_rules_note": "",
        # The model's default: the missing answer reads no fleet state.
        "memory_protection_ready": False,
        "writer_proposals_ready": False,
        "writer_proposals_exempt": False,
    }


async def test_budget_policy_round_trips_in_namespace_get(monkeypatch: pytest.MonkeyPatch) -> None:
    row = registry_row(daily_user_cost_cap_usd=2.5, budget_alert_inbox="warnings")
    out = await _get(monkeypatch, row)
    assert out.daily_user_cost_cap_usd == 2.5
    assert out.budget_alert_inbox == "warnings"
