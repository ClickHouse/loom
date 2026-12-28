"""The `namespace.get` fake answers the registry row it is given, a budget column only to a
statement that names it, and no tag registry, guide or document rules."""

from __future__ import annotations

import pytest

from tests.unit.namespace_get_fake import get_namespace, registry_row, wire_namespace_get


async def test_the_namespace_get_fake_plays_the_handler_s_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = registry_row("restricted", description="notes", budget_alert_inbox="warnings")
    assert (row["namespace"], row["classification"], row["description"]) == (
        "n",
        "restricted",
        "notes",
    )
    ch = wire_namespace_get(monkeypatch, row)
    assert "budget_alert_inbox" not in (await ch.query_one("SELECT namespace", {}) or {})
    named = await ch.query_one("SELECT budget_alert_inbox", {})
    assert named == row and ch.sql == "SELECT budget_alert_inbox"

    out = await get_namespace(monkeypatch, row)
    assert (out.found, out.namespace, out.classification) == (True, "n", "restricted")
    assert (out.tag_registry, out.guide_revision, out.guide_summary) == ([], 0, "")
    assert out.budget_alert_inbox == "warnings"
    assert (await get_namespace(monkeypatch, None)).found is False
