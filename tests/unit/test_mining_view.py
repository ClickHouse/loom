"""A source's decision mining view, the one object `list` and `inspect` serve as `mining`:
the switch and why it holds, the selection with each container's name, the budget and
quiet period with whether they are the deployment's, today's spend and the documents
waiting, read once the fleet runs the mining worker, and why a source that cannot mine is
not mined."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.knowledge.app import decision_mining, mining_view
from server.knowledge.domain import mining
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store.decision_mining import Counts
from server.settings import settings

ORG, NS = "acme", "eng"


def _chat(**changed: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "eng-chat",
        "kind": "slack",
        "source_id": "id-chat",
        "credential_mode": "shared",
    }
    return KnowledgeSource(**(fields | changed))


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Every spend and discovery read, each answering what the case put in `answers`."""
    seen: dict[str, list[Any]] = {"spent": [], "starting": [], "mail": []}

    async def spent(org: str, sources: Any, day: Any, **_: Any) -> dict[str, float]:
        seen["spent"].append(list(sources))
        return {"id-chat": 3.1}

    async def backfilling(org: str, ids: Any) -> set[str]:
        seen["starting"].append(list(ids))
        return {"id-chat"}

    async def read_mail(org: str, namespace: str, keys: Any, **_: Any) -> list[Any]:
        seen["mail"].append(list(keys))
        return []

    monkeypatch.setattr(mining_view.mining_spend, "today", spent)
    monkeypatch.setattr(decision_mining, "backfilling", backfilling)
    monkeypatch.setattr(mining_view.catalog_store, "read_mail", read_mail)
    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 25.0)
    monkeypatch.setattr(settings, "knowledge_mining_quiet_period_seconds", 21_600)
    return seen


def _views(
    sources: list[tuple[KnowledgeSource, str]],
    counts: dict[str, Counts] | None,
    names: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    return asyncio.run(mining_view.views(ORG, sources, names or {}, counts))


def test_a_view_holds_the_switch_its_reason_the_selection_by_name_and_the_counts(
    reads: dict[str, list[Any]],
) -> None:
    raw = json.dumps(
        {
            "default_reason": "origin_listed",
            "select": {"channels": ["C0B2E7Q1R", "C024BE91L"]},
            "exclude": [{"facet": "label", "values": ["wip", "draft"]}],
            "daily_budget_usd": 7.5,
        }
    )
    counts = {"id-chat": Counts(pending=12, queued=3)}
    view = _views([(_chat(), raw)], counts, {"eng-chat": {"C024BE91L": "#design"}})["eng-chat"]
    assert (view.mine_decisions, view.origin, view.default_reason) == (
        True,
        "chat",
        "origin_listed",
    )
    assert [(s.field, [(v.id, v.name) for v in s.values]) for s in view.select] == [
        ("channels", [("C024BE91L", "#design"), ("C0B2E7Q1R", "")])
    ]
    assert [(e.facet, e.values) for e in view.exclude] == [("label", ["draft", "wip"])]
    assert (view.daily_budget_usd, view.daily_budget_default) == (7.5, False)
    assert (view.quiet_period_s, view.quiet_period_default) == (21_600, True)
    # `pending` is the rows waiting beside the queued ones.
    assert (view.spent_today_usd, view.queued, view.pending) == (3.1, 3, 9)
    assert view.discovering is True and view.not_mined == ""
    assert reads["spent"] == [[(NS, "id-chat")]] and reads["starting"] == [["id-chat"]]


def test_a_default_the_switch_no_longer_has_reads_as_set_by_an_admin(
    reads: dict[str, list[Any]],
) -> None:
    raw = json.dumps({"default_reason": "origin_listed"})
    view = _views([(_chat(mine_decisions=False), raw)], {})["eng-chat"]
    assert (view.mine_decisions, view.default_reason) == (False, "set_by_admin")
    # Off, no discovery state is read.
    assert view.discovering is False and reads["starting"] == []


def test_before_the_fleet_mark_no_count_spend_or_discovery_is_read(
    reads: dict[str, list[Any]],
) -> None:
    view = _views([(_chat(), "")], None)["eng-chat"]
    assert (view.spent_today_usd, view.pending, view.queued, view.discovering) == (0.0, 0, 0, False)
    assert (view.daily_budget_usd, view.daily_budget_default) == (25.0, True)
    assert reads["spent"] == [] and reads["starting"] == []


def test_a_source_that_cannot_mine_is_served_why_and_nothing_is_read_for_it(
    reads: dict[str, list[Any]],
) -> None:
    mirrored = _chat(credential_mode="connected", access="mirrored")
    view = _views([(mirrored, "")], {})["eng-chat"]
    assert view.not_mined == mining.refusal(mirrored)
    assert view.model_dump(mode="json")["not_mined"] == view.not_mined
    assert reads == {"spent": [], "starting": [], "mail": []}
    # A source that can mine leaves `not_mined` out of its answer.
    assert "not_mined" not in _views([(_chat(), "")], {})["eng-chat"].model_dump(mode="json")
