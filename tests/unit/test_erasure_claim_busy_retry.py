"""An erasure step that finds a namespace's credit-retraction claim held, judged by the
holder the step's last take attempt read. Held by another erasure's step, the saga does
not spend the attempt, however old: the recovery worker resumes it, never abandons it for
that, and the resume that finds the claim free completes. Held by a retraction, the
attempt counts, so steady retraction traffic still ends the saga abandoned; another
failure of the same step counts too. A run that finds the claim held by another run of
its own saga leaves the row to that run. A worker-credential pass that deleted rows and
left more gives its attempt back as well. A user saga's rewrite of the user's name on
other writers' documents that still finds a name counts its attempt, and a resume runs
it whether or not the checkpoint names it. CH-free."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import leases
from server.erasure.app import owner_notices, saga, saga_steps
from server.erasure.app.saga_steps import NAMESPACE_STEPS, USER_STEPS, authority_steps
from server.erasure.store import ledger as erasure_ledger
from server.erasure.workers import recovery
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
        "purge": True,  # every saga this build runs deletes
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
    """The namespace saga's steps ahead of the usage events step, all checkpointed: the
    capture of the owner notices, which runs first, then the plane steps up to it."""
    names = [name for name, _ in authority_steps(NAMESPACE_STEPS)]
    return [owner_notices.CAPTURE_STEP, *names[: names.index("memory_usage_events.delete")]]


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
    requested_at = _now() - (timedelta(days=30) if age == "old" else timedelta(0))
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


INCOMPLETE = "worker-credential cleanup is incomplete; retry"


@pytest.mark.parametrize("deleted_rows", [True, False])
async def test_a_worker_credential_pass_that_deleted_rows_does_not_spend_the_attempt(
    monkeypatch: pytest.MonkeyPatch, deleted_rows: bool
) -> None:
    """The worker-credential step asks for a bounded time and fails while an account is
    unconfirmed. A pass that deleted rows left less for the next one, so a scope that
    needs more passes than the attempts budget still ends; a pass that deleted none
    counts, so a worker that never confirms ends the saga abandoned."""
    from server.core.errors import OverloadedError
    from server.knowledge.app.mcp_worker_credentials import CleanupProgressed

    rows, audits = _recorded(monkeypatch)
    error = CleanupProgressed if deleted_rows else OverloadedError

    async def revoke(org: str, namespace: object) -> int:
        raise error(INCOMPLETE, retry_after_s=1)

    # The step runs only under the Postgres authority: here it stands alone.
    monkeypatch.setattr(
        saga, "authority_steps", lambda steps: [("worker_credentials.revoke", revoke)]
    )
    row = _ledger_row(attempts=4, requested_at=_now(), done=[])
    cfg = recovery.RecoveryConfig(max_attempts=5)
    for _ in range(2 if deleted_rows else 1):  # resumed again while rows are deleted
        result = recovery.RecoveryResult()
        written = len(rows)
        await recovery._recover_one(row=row, cfg=cfg, result=result)  # type: ignore[arg-type]
        # The saga's own row of this pass; an abandonment writes another after it.
        failed = next(r for r in rows[written:] if r["status"] == "failed")
        assert failed["failure_reason"] == f"worker_credentials.revoke: OVERLOADED: {INCOMPLETE}"
        assert failed["attempts"] == (4 if deleted_rows else 5)
        assert result.failed_permanently == int(not deleted_rows)
        assert ("erasure.abandoned" in audits) is not deleted_rows
        row = {**row, "attempts": failed["attempts"], "failure_reason": failed["failure_reason"]}


@pytest.mark.parametrize("confirmed", [1, 0])
async def test_a_bounded_pass_names_whether_it_deleted_rows(
    monkeypatch: pytest.MonkeyPatch, confirmed: int
) -> None:
    """One page of two accounts, of which `confirmed` are confirmed and deleted and the
    rest pending: the error is the one that gives the attempt back only when a row went."""
    import asyncio
    from uuid import uuid4

    from server.core.errors import OverloadedError
    from server.knowledge.app import mcp_worker_credentials as credentials
    from server.knowledge.store.pg_mcp_worker_enrollment import AccountKey

    accounts = [(AccountKey("o", "A", "person", uuid4(), "a" * 64, uuid4()), 1) for _ in range(2)]
    connections = tuple(account.connection_id for account, _ in accounts[:confirmed])

    async def page(after: object) -> list[tuple[AccountKey, int]]:
        return accounts if after is None else []

    async def revoke_accounts(rows: object, *, until: float) -> credentials.Revoked:
        return credentials.Revoked(connections, 0, 2 - confirmed)

    async def delete_accounts(org: str, ids: tuple[object, ...], *, before: object) -> int:
        return len(ids)

    monkeypatch.setattr(credentials, "revoke_accounts", revoke_accounts)
    monkeypatch.setattr(credentials.enrollment, "delete_accounts", delete_accounts)
    until = asyncio.get_running_loop().time() + 5
    with pytest.raises(OverloadedError, match=INCOMPLETE) as failed:
        await credentials._revoke_pages("o", page, before=None, until=until)
    assert isinstance(failed.value, credentials.CleanupProgressed) is bool(confirmed)
    assert failed.value.extra == {"retry_after_s": 1}


PEOPLE = "document_people.scrub"  # the rewrite of a user's name on other writers' documents
COPY = "authority_copy.forget"  # the removal from a pre-copy, which follows the rewrite
STILL_NAMED = f"{PEOPLE}: BACKEND_UNAVAILABLE: documents still name the user after 3 rewrites"


def _before_the_name_rewrite() -> list[str]:
    """A user saga's steps ahead of the name rewrite, all checkpointed: every other Loom
    step but the removal from a pre-copy, which follows the rewrite, and each external
    backend's."""
    names = [name for name, _ in authority_steps(USER_STEPS) if name not in (PEOPLE, COPY)]
    return [*names, "langfuse.delete_user", "clickstack.delete_user"]


def _past_the_record() -> list[str]:
    """A user saga's checkpoint once an attempt ran the name rewrite, the removal from a
    pre-copy and the record of held documents and failed its census: every step but the
    census."""
    return [*_before_the_name_rewrite(), PEOPLE, COPY, "erasure_hold_waits.record"]


def _user_row(*, attempts: int, done: list[str] | None = None) -> dict[str, Any]:
    done = _before_the_name_rewrite() if done is None else done
    row = _ledger_row(attempts=attempts, requested_at=_now(), done=done)
    return {**row, "scope_type": "user_id", "scope_value": "alice"}


def _names_read(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The read of the documents that name the user: one address while `stored`, and
    how many `reads` were made."""
    named: dict[str, Any] = {"stored": True, "reads": 0}

    async def documents_naming(org: str, spellings: Any, **kw: Any) -> list[tuple[str, str]]:
        named["reads"] += 1
        return [("docs", "kb://a.md")] if named["stored"] else []

    monkeypatch.setattr(saga_steps.living_steps, "documents_naming", documents_naming)
    return named


async def test_a_name_still_stored_fails_the_name_rewrite_with_a_counted_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user saga whose checkpoint names every step ahead of the name rewrite, resumed
    while a read after the last rewrite still finds a name: the row is `failed` naming
    `document_people.scrub`, the attempt counts, none of the removal from a pre-copy,
    the record of held documents and the saga's census is checkpointed, and the row's
    `residue` counts the version that still names the user. The attempt that spends the
    budget abandons the saga with that step as its last reason. Fails when a resume skips
    the rewrite, gives its attempt back, or writes the failed row without the count."""
    rows, audits = _recorded(monkeypatch)
    _names_read(monkeypatch)

    async def one_version_left(*a: Any, **kw: Any) -> tuple[dict[str, int], dict[str, Any]]:
        return {"loom.documents": 1}, {}

    # The census after a failed step: one version of a document still names the user.
    monkeypatch.setattr(saga.erasure_census, "evidence_census", one_version_left)
    row = _user_row(attempts=3)
    cfg = recovery.RecoveryConfig(max_attempts=5)
    result = recovery.RecoveryResult()
    await recovery._recover_one(row=row, cfg=cfg, result=result)  # type: ignore[arg-type]
    failed = rows[-1]
    assert failed["status"] == "failed" and failed["attempts"] == 4
    assert failed["failure_reason"].startswith(STILL_NAMED)
    assert failed["residue_count"] == 1
    assert json.loads(failed["residue"]) == {"loom.documents": 1}
    assert set(failed["steps_completed"]) == set(row["steps_completed"])
    assert not {PEOPLE, COPY, "erasure_hold_waits.record", "verify.residue"} & set(
        failed["steps_completed"]
    )
    assert result.failed_permanently == 0 and "erasure.abandoned" not in audits
    row = {
        **row,
        "attempts": failed["attempts"],
        "failure_reason": failed["failure_reason"],
        "steps_completed": failed["steps_completed"],
    }
    result = recovery.RecoveryResult()
    await recovery._recover_one(row=row, cfg=cfg, result=result)  # type: ignore[arg-type]
    assert result.failed_permanently == 1 and audits[-1] == "erasure.abandoned"
    abandoned = rows[-1]
    assert abandoned["status"] == "failed" and abandoned["attempts"] == 5
    assert abandoned["failure_reason"].startswith(f"max_attempts (5) exceeded; last: {STILL_NAMED}")
    assert PEOPLE not in abandoned["steps_completed"]


async def test_a_resume_that_finds_no_name_completes_with_the_rewrite_checkpointed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same saga resumed once no document names the user: the rewrite, the removal
    from a pre-copy, the record of held documents and the census run, in that order, and
    the saga completes with the four checkpointed. Fails when the rewrite is left out of
    `steps_completed` or runs after the record of held documents, or when the removal
    runs anywhere but between the two."""
    rows, audits = _recorded(monkeypatch)
    _names_read(monkeypatch)["stored"] = False
    row = _user_row(attempts=1)
    result = recovery.RecoveryResult()
    cfg = recovery.RecoveryConfig(max_attempts=5)
    await recovery._recover_one(row=row, cfg=cfg, result=result)  # type: ignore[arg-type]
    assert result.completed == 1 and rows[-1]["status"] == "completed"
    assert rows[-1]["attempts"] == 2 and "erasure.abandoned" not in audits
    # Each checkpoint adds the step that just ran: the order the four ran in.
    ran = [
        (set(after["steps_completed"]) - set(before["steps_completed"])).pop()
        for before, after in zip([row, *rows], rows, strict=False)
        if set(after["steps_completed"]) - set(before["steps_completed"])
    ]
    assert ran == [PEOPLE, COPY, "erasure_hold_waits.record", "verify.residue"]


async def test_an_erasure_abandoned_at_the_name_rewrite_does_not_list_it_as_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user saga whose checkpoint names the name rewrite and the record of held
    documents, resumed with a name stored on the attempt that spends the budget: the
    rewrite fails, and neither the abandoned row's `steps_completed` nor the
    `erasure.abandoned` audit row's `completed_steps` lists it, nor the record of held
    documents, which every run runs again and this one did not reach. Fails when the
    terminal row is written from the checkpoint the attempt started from in place of the
    steps the run ended with."""
    rows, audits = _recorded(monkeypatch)
    _names_read(monkeypatch)
    abandonments: list[dict[str, Any]] = []
    emit = saga.audit.emit

    async def _emit(**kw: Any) -> None:
        if kw["event_type"] == "erasure.abandoned":
            abandonments.append(kw["subject"])
        await emit(**kw)

    monkeypatch.setattr(saga.audit, "emit", _emit)
    row = _user_row(attempts=4, done=_past_the_record())
    result = recovery.RecoveryResult()
    cfg = recovery.RecoveryConfig(max_attempts=5)
    await recovery._recover_one(row=row, cfg=cfg, result=result)  # type: ignore[arg-type]
    assert result.failed_permanently == 1 and audits[-1] == "erasure.abandoned"
    failed, abandoned = rows[-2:]
    assert failed["failure_reason"].startswith(STILL_NAMED)
    assert abandoned["failure_reason"].startswith(f"max_attempts (5) exceeded; last: {STILL_NAMED}")
    # The removal from a pre-copy stays listed: only a census count opens it again.
    kept = sorted([*_before_the_name_rewrite(), COPY])
    assert failed["steps_completed"] == kept
    assert abandoned["steps_completed"] == kept and abandoned["current_step"] == len(kept)
    (subject,) = abandonments
    assert subject["completed_steps"] == kept


async def test_a_namespace_erasure_abandoned_at_a_step_its_census_reopened_does_not_list_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace saga whose checkpoint names every Loom step, resumed with a census
    count for `loom.memory` on the attempt that spends the budget: the count opens
    `memory.tombstone` again, the step fails, and neither the abandoned row's
    `steps_completed` nor the `erasure.abandoned` audit row's `completed_steps` lists
    it. The steps the run did not open again stay listed. Fails when the terminal row
    adds the checkpoint the attempt started from to the steps the run ended with."""
    rows, audits = _recorded(monkeypatch)
    abandonments: list[dict[str, Any]] = []
    emit = saga.audit.emit

    async def _emit(**kw: Any) -> None:
        if kw["event_type"] == "erasure.abandoned":
            abandonments.append(kw["subject"])
        await emit(**kw)

    async def times_out(org: str, namespace: object) -> int:
        raise TimeoutError("a mutation timed out")

    owner = "memory.tombstone"  # the step that owns `loom.memory` in the census
    steps = tuple((name, times_out if name == owner else fn) for name, fn in NAMESPACE_STEPS)
    monkeypatch.setattr(saga, "NAMESPACE_STEPS", steps)
    monkeypatch.setattr(saga.audit, "emit", _emit)
    planes = [name for name, _ in authority_steps(NAMESPACE_STEPS)]
    done = [owner_notices.CAPTURE_STEP, *planes, owner_notices.NOTIFY_STEP]
    row = _ledger_row(attempts=4, requested_at=_now(), done=done)
    row["residue"] = json.dumps({"loom.memory": 1})
    result = recovery.RecoveryResult()
    cfg = recovery.RecoveryConfig(max_attempts=5)
    await recovery._recover_one(row=row, cfg=cfg, result=result)  # type: ignore[arg-type]
    assert result.failed_permanently == 1 and audits[-1] == "erasure.abandoned"
    failed, abandoned = rows[-2:]
    assert failed["failure_reason"].startswith(f"{owner}: ")
    assert abandoned["failure_reason"].startswith(f"max_attempts (5) exceeded; last: {owner}: ")
    kept = sorted(set(done) - {owner})
    assert failed["steps_completed"] == kept
    assert abandoned["steps_completed"] == kept and abandoned["current_step"] == len(kept)
    (subject,) = abandonments
    assert subject["completed_steps"] == kept


async def test_a_resume_runs_the_name_rewrite_and_the_record_its_checkpoint_names_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same checkpoint resumed once no document names the user: the rewrite runs
    again, with one read of the names, the record of held documents runs again after
    it, and the census completes the saga. Fails when a resume skips a rewrite or a
    record its checkpoint names."""
    rows, audits = _recorded(monkeypatch)
    named = _names_read(monkeypatch)
    named["stored"] = False
    recorded: list[str] = []

    async def record_held_waits(*a: Any, **kw: Any) -> int:
        recorded.append("erasure_hold_waits.record")
        return 0

    monkeypatch.setattr(saga, "record_held_waits", record_held_waits)
    row = _user_row(attempts=1, done=_past_the_record())
    result = recovery.RecoveryResult()
    cfg = recovery.RecoveryConfig(max_attempts=5)
    await recovery._recover_one(row=row, cfg=cfg, result=result)  # type: ignore[arg-type]
    assert result.completed == 1 and rows[-1]["status"] == "completed"
    assert "erasure.abandoned" not in audits
    assert named["reads"] == 1 and recorded == ["erasure_hold_waits.record"]
    # One checkpoint for each step that ran, the rewrite, the record and the census,
    # then the terminal row.
    assert [r["status"] for r in rows] == [*["in_progress"] * 3, "completed"]
    assert set(rows[0]["steps_completed"]) == {*_before_the_name_rewrite(), COPY, PEOPLE}
    assert set(rows[1]["steps_completed"]) == set(_past_the_record())
    assert set(rows[-1]["steps_completed"]) == {*_past_the_record(), "verify.residue"}
