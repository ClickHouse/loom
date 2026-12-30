"""A stored rule may authorize only the selected shared maintenance actions."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from server.core.errors import AuthInsufficientError
from server.identity.app import namespace
from server.memory.app import curator_maintenance as maintenance
from server.memory.domain.proposal_policy import CuratorMaintenance, parse_policy
from server.settings import settings

RULE = {"key_prefix": "alerts/", "actions": ["preference"]}


@pytest.mark.parametrize(
    "change",
    [
        {"key_prefix": "*"},
        {"key_prefix": "/"},
        {"key_prefix": "abc"},
        {"actions": []},
        {"actions": ["delete"]},
        {"actions": ["rotate"]},
        {"actions": ["direct", "direct"]},
        {"max_changes": 101},
        {"expiry_days": 13},
        {"pin_sessions": True},
        {"pin_cap": 6},
        {"mode": "enabled"},
        {"conversions": {}},
    ],
)
def test_only_bounded_scoped_rules(change: dict[str, Any]) -> None:
    data = {**RULE, **change}
    with pytest.raises(ValidationError):
        CuratorMaintenance.model_validate(data)
    policy = parse_policy(
        {
            "mode": "auto",
            "maintenance": data,
            "promotion": {"key_prefix": "support/", "topic": "help"},
        }
    )
    assert policy.maintenance is None and policy.promotion and policy.mode == "auto"


async def test_resuming_a_schedule_requires_a_person(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(namespace.reviewers, "own_admin_call", AsyncMock(return_value=False))
    row = {
        "org": "o",
        "namespace": "team",
        "curator_mode": "findings",
        "proposal_policy": {"maintenance": RULE},
    }
    with pytest.raises(AuthInsufficientError):
        await namespace._admit_promotion(row, {**row, "curator_mode": "off"})
    with pytest.raises(AuthInsufficientError):
        await namespace._admit_promotion(row, {**row, "proposal_policy": {}})
    with pytest.raises(AuthInsufficientError):
        await namespace._admit_promotion(row, {**row, "active": False})


def _entry(key: str, **changes: Any) -> Any:
    return SimpleNamespace(
        **{
            "fact_scope": "everywhere",
            "memory_key": key,
            "content_sha256": "hash",
            "user_id": "-",
            "session_id": "-",
            "memory_type": "preference",
            "sensitivity": "",
            "agent": "bot",
            "tags": [],
            "expires_at": None,
            "status": "proposed",
            **changes,
        }
    )


async def test_maintenance_rechecks_rule_before_each_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rule = CuratorMaintenance.model_validate(
        {**RULE, "mode": "apply", "actions": ["reject_preferences"], "max_changes": 2}
    )
    rows = [
        _entry("other/log"),
        _entry("alerts/one", user_id="private"),
        _entry("alerts/two", session_id="session"),
        _entry("alerts/three", sensitivity="high"),
        _entry("alerts/four", tags=["private-to:reader"]),
        _entry("alerts/five"),
        _entry("alerts/five"),
        _entry("alerts/six"),
        _entry("alerts/seven"),
        _entry("alerts/eight"),
    ]
    page = SimpleNamespace(entries=rows, truncated=False)
    monkeypatch.setattr(maintenance, "handle_memory_list", AsyncMock(return_value=page))
    monkeypatch.setattr(maintenance, "_head", AsyncMock(return_value=True))
    reject = AsyncMock(return_value=True)
    monkeypatch.setattr(maintenance, "_reject", reject)
    checks = AsyncMock(side_effect=[True, True, False])
    monkeypatch.setattr(maintenance._Pass, "current", checks)
    work = maintenance._Pass("o", "team", rule, lambda: None)
    await work.scan()
    reject.assert_awaited_once_with("o", "team", rows[7])
    assert work.matched == 2 and work.changed == 1


async def test_preview_never_writes_and_incomplete_scans_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = SimpleNamespace(entries=[_entry("alerts/new")], truncated=True)
    rule = {**RULE, "actions": ["reject_preferences"]}
    monkeypatch.setattr(maintenance, "handle_memory_list", AsyncMock(return_value=page))
    monkeypatch.setattr(maintenance, "_head", AsyncMock(return_value=True))
    from server.core.ch import sequential_reads_var

    async def current(self: Any) -> bool:
        assert sequential_reads_var.get()
        return True

    monkeypatch.setattr(maintenance._Pass, "current", current)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    policy = parse_policy({"maintenance": rule})
    monkeypatch.setattr(maintenance.proposals, "policy_for", AsyncMock(return_value=policy))
    reject = AsyncMock()
    monkeypatch.setattr(maintenance, "_reject", reject)
    first = await maintenance.maintain("o", "team", 30, lambda: None)
    assert first["incomplete"] and not first["matched"]
    page.truncated = False
    next_run = await maintenance.maintain("o", "team", 30, lambda: None)
    assert next_run["matched"] == next_run["preview"] == 1
    reject.assert_not_awaited()


async def test_pausing_after_curator_was_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(namespace.reviewers, "own_admin_call", AsyncMock(return_value=True))
    prior = {
        "org": "o",
        "namespace": "team",
        "curator_mode": "off",
        "proposal_policy": {"maintenance": RULE},
    }
    row = {**prior, "proposal_policy": {"maintenance": {**RULE, "mode": "paused"}}}
    await namespace._admit_promotion(row, prior)
    updated = namespace._updated_policy(parse_policy({"min_passes": 4}), row)
    policy = parse_policy(updated)
    assert policy.min_passes == 4 and policy.maintenance and policy.maintenance.mode == "paused"


@pytest.mark.parametrize("scope", ["person", "session", "branch"])
def test_scope_tags_keep_an_entry_out_of_maintenance(scope: str) -> None:
    rule = CuratorMaintenance.model_validate(RULE)
    assert not maintenance._eligible(_entry("alerts/key", fact_scope=scope), rule)


async def test_usage_can_reach_the_session_threshold_across_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    now = datetime.now(UTC)

    async def served(query: Any) -> Any:
        return SimpleNamespace(
            coverage=SimpleNamespace(complete=True),
            total=201 if not query.offset else None,
            runs=[
                SimpleNamespace(run_id=str(i), session_id=str(i), started_at=now.isoformat())
                for i in range(query.offset, min(201, query.offset + query.limit))
            ],
        )

    monkeypatch.setattr(maintenance, "handle_run_list", served)
    assert await maintenance._usage("o", "team", _entry("alerts/key"), now, 7) == (201, 201)
