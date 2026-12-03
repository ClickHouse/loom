"""An erasure step that finds a namespace's credit-retraction claim held does not spend
an attempt: the recovery worker resumes the saga, never abandons it for that, and the
resume that finds the claim free completes. CH-free."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import leases
from server.erasure.app import saga
from server.erasure.domain.failure_reason import CLAIM_BUSY_REASON
from server.erasure.store import ledger as erasure_ledger
from server.erasure.workers import recovery
from tests.unit.erasure_saga_stub import saga_runner

pytestmark = pytest.mark.usefixtures("no_mirrors")


async def test_a_saga_that_finds_a_claim_held_resumes_without_spending_an_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saga_runner(monkeypatch)  # the stub ClickHouse: every step reaches its mutation
    rows: list[dict[str, Any]] = []
    audits: list[str] = []

    async def _insert(row: Any) -> None:
        rows.append(dict(row))

    async def _emit(**kw: Any) -> None:
        audits.append(kw["event_type"])

    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", _insert)
    monkeypatch.setattr(saga.audit, "emit", _emit)
    held = {"claim": True}
    take = leases.take

    async def claim(name: str, **kw: Any) -> leases.Lease | None:
        if held["claim"] and name.startswith("run.retract_credit/"):
            return None  # another erasure's step keeps it while its mutation runs
        return await take(name, **kw)

    monkeypatch.setattr(leases, "take", claim)
    # A saga with four attempts spent, one short of the budget.
    row: dict[str, Any] = {
        "id": "e1",
        "org": "o",
        "scope_type": "namespace",
        "scope_value": "A",
        "requester": "dpo@y",
        "actor": "human:admin@o",
        "urgency": "normal",
        "purge": False,
        "attempts": 4,
        "steps_completed": [],
        "requested_at": datetime.now(UTC).replace(tzinfo=None),
        "failure_reason": "memory.tombstone: TIMEOUT",
        "residue": "",
    }
    cfg = recovery.RecoveryConfig(max_attempts=5)
    for _ in range(2):  # resumed twice while the claim stays held
        result = recovery.RecoveryResult()
        await recovery._recover_one(row=row, cfg=cfg, result=result)  # type: ignore[arg-type]
        failed = rows[-1]
        assert failed["status"] == "failed"
        assert failed["failure_reason"].endswith(f"namespace A: {CLAIM_BUSY_REASON}")
        assert failed["attempts"] == 4
        assert result.failed_permanently == 0 and "erasure.abandoned" not in audits
        # The next pass resumes the row the attempt left.
        row = {
            **row,
            "attempts": failed["attempts"],
            "failure_reason": failed["failure_reason"],
            "steps_completed": failed["steps_completed"],
        }
    held["claim"] = False
    result = recovery.RecoveryResult()
    await recovery._recover_one(row=row, cfg=cfg, result=result)  # type: ignore[arg-type]
    assert result.completed == 1
    assert rows[-1]["status"] == "completed" and rows[-1]["attempts"] == 5
    assert "erasure.abandoned" not in audits
