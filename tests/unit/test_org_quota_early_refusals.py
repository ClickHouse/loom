"""The early refusals at an org's memories limit under the ClickHouse authority: a run
that commits in batches is refused whole before its first, the curator drafts nothing for
an org with no room, and an instance import names a target org it would take past its
limit, or whose usage it cannot know."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.cli import instance_import
from server.cli.instance_plan import NsDecision
from server.core import org_quota, pg
from server.core import runtime_overrides as ro
from server.core.errors import QuotaExceededError
from server.identity.app import namespace_snapshot
from server.memory.app import copy_rules
from server.memory.workers import curator

NOW = datetime(2026, 6, 1)


@pytest.fixture(autouse=True)
def limited(monkeypatch: pytest.MonkeyPatch) -> None:
    """Org `o` holds 1 memory of its limit of 3."""
    org_quota.reset()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    org_quota.set_limit("o", org_quota.MEMORIES, 3)
    org_quota.record("o", org_quota.MEMORIES, 1)
    yield
    org_quota.reset()


def _memory(key: str, version: int, *, deleted: bool = False) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "version": version,
        "tombstoned_at": NOW if deleted else None,
        "capture_origin": "",
    }


async def _restore(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> AsyncMock:
    held = AsyncMock()
    monkeypatch.setattr(namespace_snapshot, "_restore_payload", AsyncMock(return_value=(rows, 0)))
    monkeypatch.setattr(namespace_snapshot.memory_snapshot, "refuse_held", held)
    monkeypatch.setattr(namespace_snapshot.blacklist_guard, "enforce_rows", AsyncMock())
    monkeypatch.setattr(namespace_snapshot, "account_change", lambda *a: nullcontext())
    monkeypatch.setattr(namespace_snapshot, "_done_counts", AsyncMock(return_value=None))
    monkeypatch.setattr(namespace_snapshot, "_authenticate_capture", AsyncMock())
    monkeypatch.setattr(namespace_snapshot, "_require_recoverable_restore_fleet", AsyncMock())
    setup = AsyncMock()
    monkeypatch.setattr(namespace_snapshot, "_setup_target", setup)
    input: Any = SimpleNamespace(org="o", target_namespace="n")
    run = namespace_snapshot._RestoreRun(input, object(), "human:x", ("00" * 32,))
    monkeypatch.setattr(run, "read", AsyncMock(return_value=None))
    monkeypatch.setattr(run, "target", AsyncMock(return_value=None))
    journal = AsyncMock()
    monkeypatch.setattr(run, "write", journal)
    try:
        await namespace_snapshot._prepare_restore(run)
    except QuotaExceededError:
        setup.assert_not_awaited()
        journal.assert_not_awaited()
        raise
    setup.assert_awaited_once()
    return held


@pytest.mark.asyncio
async def test_a_restore_past_the_limit_is_refused_before_it_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two keys live, one whose last row is deleted: two new heads fit.
    fits = [_memory("k1", 1), _memory("k2", 1), _memory("k3", 1), _memory("k3", 2, deleted=True)]
    assert (await _restore(monkeypatch, fits)).await_count == 1
    with pytest.raises(QuotaExceededError) as e:
        await _restore(monkeypatch, [*fits, _memory("k4", 1)])
    assert e.value.extra["adding"] == 3


def _judged(n: int) -> Any:
    outcome = SimpleNamespace(status="would_apply", reason=None)
    return SimpleNamespace(
        outcomes=[outcome] * n,
        rows=[object()] * n,
        stopped=0,
        stopped_rows=[],
        truncated=False,
    )


@pytest.mark.asyncio
async def test_a_copy_rule_run_past_the_limit_proposes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    propose = AsyncMock()
    monkeypatch.setattr(copy_rules, "_evaluate", AsyncMock(return_value=_judged(3)))
    monkeypatch.setattr(copy_rules, "_propose", propose)
    stored = {"org": "o", "namespace": "n", "rule_id": "r", "from_namespace": "s", "revision": 1}
    with pytest.raises(QuotaExceededError):
        await copy_rules.evaluated(
            stored,
            SimpleNamespace(),  # type: ignore[arg-type]
            dry_run=False,
            scope=SimpleNamespace(),  # type: ignore[arg-type]
            actor="human:x",
            audit_actor="human:x",
            trigger="request",
            now=NOW,
            ch=None,
        )
    propose.assert_not_awaited()


def test_the_curator_drafts_only_for_an_org_with_room() -> None:
    assert curator._memory_room("o")
    org_quota.record("o", org_quota.MEMORIES, 2)
    assert not curator._memory_room("o")
    assert curator._memory_room("other-org-with-no-limit")


def _decision(action: str) -> NsDecision:
    return NsDecision("src", "ns", "o", "ns", action)  # type: ignore[arg-type]


def test_a_created_namespace_counts_every_head_and_a_merge_only_live_ones() -> None:
    superseded = SimpleNamespace(status="superseded", redacted_at=None, expires_at=None)
    active = SimpleNamespace(status="active", redacted_at=None, expires_at=None)
    assert instance_import._lands(_decision("create"), superseded, NOW)
    assert not instance_import._lands(_decision("merge"), superseded, NOW)
    assert instance_import._lands(_decision("merge"), active, NOW)
    assert not instance_import._lands(_decision("create"), None, NOW)


def _problems(landing: dict[tuple[str, str], int]) -> list[str]:
    from collections import Counter

    plan: Any = SimpleNamespace(problems=[])
    instance_import._quota_problems(plan, Counter(landing))
    return plan.problems


def test_an_import_names_an_org_it_would_take_past_its_limit_once_counted() -> None:
    # No count read yet: the check cannot know the org's usage.
    assert _problems({("o", "memories"): 1}) == [
        "o: the org's live memories are not counted yet, so its limit cannot be checked: "
        "plan again once the org_usage_measure worker has run"
    ]
    org_quota._pass_at = NOW.timestamp()  # a count was read
    assert _problems({("o", "memories"): 2, ("free", "memories"): 50}) == []
    assert _problems({("o", "memories"): 3}) == [
        "o: the import writes 3 live memories, past the 2 the org's limit leaves: a "
        "platform admin raises it (/v1/admin/tenant_quota.set) first"
    ]


@pytest.mark.asyncio
async def test_a_cli_process_reads_the_limits_and_the_counts_before_it_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_quota.reset()
    snapshot: ro.Snapshot = {ro.TENANT_QUOTA: {("o", "memories"): {"limit": 5}}}
    monkeypatch.setattr(ro, "load", AsyncMock(return_value=snapshot))
    refresh = AsyncMock(return_value=0)
    monkeypatch.setattr(org_quota, "refresh", refresh)
    await org_quota.load_once()
    assert org_quota.limit("o", org_quota.MEMORIES) == 5
    refresh.assert_awaited_once()
    # Under the Postgres authority nothing is read.
    monkeypatch.setattr(pg, "enabled", lambda: True)
    ro.load.reset_mock()  # type: ignore[attr-defined]
    await org_quota.load_once()
    ro.load.assert_not_awaited()  # type: ignore[attr-defined]
