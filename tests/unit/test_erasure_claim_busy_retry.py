"""An erasure step that finds a namespace's credit-retraction claim held, judged by the
holder the step's last take attempt read. Held by another erasure's step, the saga does
not spend the attempt, however old: the recovery worker resumes it, never abandons it for
that, and the resume that finds the claim free completes. Held by a retraction, the
attempt counts, so steady retraction traffic still ends the saga abandoned; another
failure of the same step counts too. A run that finds the claim held by another run of
its own saga leaves the row to that run. CH-free."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import leases
from server.erasure.app import saga
from server.erasure.app.saga_steps import NAMESPACE_STEPS, authority_steps
from server.erasure.store import ledger as erasure_ledger
from server.erasure.workers import recovery
from server.settings import settings
from tests.unit.erasure_saga_stub import saga_runner

pytestmark = pytest.mark.usefixtures("no_mirrors")

BUSY = "namespace A: a credit retraction or another erasure holds its claim; recovery retries"
CLAIM = "run.retract_credit/"
# What the last take attempt read: another erasure's step, and a retraction's process.
OTHER_ERASURE = "erasure/e2/host-b:2:0b1c2d3e"
RETRACTION = "host-c:3:0c1d2e3f"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _ledger_row(*, attempts: int, requested_at: datetime, done: list[str]) -> dict[str, Any]:
    return {
        "id": "e1",
        "org": "o",
        "scope_type": "namespace",
        "scope_value": "A",
        "requester": "dpo@y",
        "actor": "human:admin@o",
        "urgency": "normal",
        "purge": False,
        "attempts": attempts,
        "steps_completed": done,
        "requested_at": requested_at,
        "failure_reason": "memory.tombstone: TIMEOUT",
        "residue": "",
    }


def _recorded(monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict[str, Any]], list[str]]:
    """The saga stub, with the checkpoints and audit events it writes recorded."""
    saga_runner(monkeypatch)  # the stub ClickHouse: every step reaches its mutation
    rows: list[dict[str, Any]] = []
    audits: list[str] = []

    async def _insert(row: Any) -> None:
        rows.append(dict(row))

    async def _emit(**kw: Any) -> None:
        audits.append(kw["event_type"])

    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", _insert)
    monkeypatch.setattr(saga.audit, "emit", _emit)
    return rows, audits


def _before_usage_step() -> list[str]:
    """The namespace saga's steps ahead of the usage events step, all checkpointed."""
    names = [name for name, _ in authority_steps(NAMESPACE_STEPS)]
    return names[: names.index("memory_usage_events.delete")]


async def test_a_saga_that_finds_a_claim_held_resumes_without_spending_an_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows, audits = _recorded(monkeypatch)
    held = {"claim": True}
    take = leases.take

    async def claim(name: str, **kw: Any) -> leases.Lease | None:
        if held["claim"] and name.startswith(CLAIM):
            # another erasure's step keeps it while its mutation runs
            raise leases.LeaseBusy(name, OTHER_ERASURE)
        return await take(name, **kw)

    monkeypatch.setattr(leases, "take", claim)
    # A saga with four attempts spent, one short of the budget.
    row = _ledger_row(attempts=4, requested_at=_now(), done=[])
    cfg = recovery.RecoveryConfig(max_attempts=5)
    for _ in range(2):  # resumed twice while the claim stays held
        result = recovery.RecoveryResult()
        await recovery._recover_one(row=row, cfg=cfg, result=result)  # type: ignore[arg-type]
        failed = rows[-1]
        assert failed["status"] == "failed"
        assert (
            failed["failure_reason"] == f"memory_usage_events.delete: BACKEND_UNAVAILABLE: {BUSY}"
        )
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


@pytest.mark.parametrize(
    ("failure", "age", "counted"),
    [
        ("erasure", "young", False),
        # however old: that step keeps the claim at most one mutation wait
        ("erasure", "old", False),
        # steady retraction traffic: counting it ends the saga abandoned for a person
        ("retraction", "young", True),
        ("retraction", "old", True),
        ("unread", "young", True),  # the last attempt read no holder: not an erasure's
        ("store", "young", True),  # the lease store did not answer: the saga's own failure
    ],
)
async def test_only_a_claim_another_erasure_holds_gives_the_attempt_back(
    monkeypatch: pytest.MonkeyPatch, failure: str, age: str, counted: bool
) -> None:
    rows, audits = _recorded(monkeypatch)
    take = leases.take
    holder = {"erasure": OTHER_ERASURE, "retraction": RETRACTION, "unread": None}

    async def claim(name: str, **kw: Any) -> leases.Lease | None:
        if not name.startswith(CLAIM):
            return await take(name, **kw)
        if failure == "store":
            raise leases.LeaseUnavailable("the lease store did not answer", operation=name)
        raise leases.LeaseBusy(name, holder[failure])

    monkeypatch.setattr(leases, "take", claim)
    # Old: past the request by four mutation waits and more.
    old = timedelta(seconds=4 * settings.erasure_mutation_wait_s + 60)
    requested_at = _now() - (old if age == "old" else timedelta(0))
    row = _ledger_row(attempts=4, requested_at=requested_at, done=[])
    result = recovery.RecoveryResult()
    cfg = recovery.RecoveryConfig(max_attempts=5)
    await recovery._recover_one(row=row, cfg=cfg, result=result)  # type: ignore[arg-type]
    failed = next(r for r in rows if r["status"] == "failed")
    assert failed["failure_reason"].startswith("memory_usage_events.delete: BACKEND_UNAVAILABLE")
    assert failed["attempts"] == (5 if counted else 4)
    assert result.failed_permanently == int(counted)
    assert ("erasure.abandoned" in audits) is counted


@pytest.mark.parametrize("same_saga", [True, False])
async def test_a_run_that_finds_its_own_sagas_claim_held_leaves_the_row_to_it(
    monkeypatch: pytest.MonkeyPatch, same_saga: bool
) -> None:
    """The saga's first run is still in the usage step, waiting on its mutation past the
    stale threshold, so recovery resumes a copy. The copy's claim names the erasure, and
    when the holder its last attempt read is a run of the same erasure the copy writes
    nothing: no failed checkpoint, no audit row, no census, and no abandonment at the
    attempts budget. The holder is not read again: here it has let go by the time the step
    gives up (the stub store holds no key). A holder of another erasure fails the step as
    before, an attempt given back."""
    rows, audits = _recorded(monkeypatch)
    holders: list[str] = []
    other = "e1" if same_saga else "e2"

    async def claim(name: str, **kw: Any) -> leases.Lease | None:
        holders.append(kw["holder"])
        # the first run keeps it while its mutation runs
        raise leases.LeaseBusy(name, f"erasure/{other}/host-a:1:0a1b2c3d")

    tails: list[str] = []

    async def census_tail(*a: Any, **kw: Any) -> None:
        tails.append("census")

    monkeypatch.setattr(leases, "take", claim)
    monkeypatch.setattr(saga, "_census_tail", census_tail)
    row = _ledger_row(attempts=3, requested_at=_now(), done=_before_usage_step())
    result = recovery.RecoveryResult()
    cfg = recovery.RecoveryConfig(max_attempts=4)  # this attempt would spend the budget
    await recovery._recover_one(row=row, cfg=cfg, result=result)  # type: ignore[arg-type]
    (holder,) = holders
    assert holder.startswith("erasure/e1/") and holder != "erasure/e1/host-a:1:0a1b2c3d"
    if same_saga:
        assert rows == [] and audits == [] and tails == []
        assert result.failed_permanently == 0 and result.errors == []
    else:
        assert [(r["status"], r["attempts"]) for r in rows] == [("failed", 3)]
        assert audits == ["erasure.failed"] and tails == ["census"]
