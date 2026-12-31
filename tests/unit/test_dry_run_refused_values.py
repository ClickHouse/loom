"""A dry run answers the refusal its write's commit gives a deleted text.

The commit checks each row it inserts against the namespace's deletions
(`refusals.check_clickhouse`, `refusals.check_postgres`). A dry run stops before the
commit, so it runs that check itself on the rows the insert would send. The refusal
policy is a stand-in that answers as `loom.memory_refusals` does.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core import pg
from server.core.errors import BackendUnavailableError, ErasureUnfinished, ValidationError
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
from server.memory.app import bulk_set
from server.memory.app import write as write_mod
from server.memory.domain.conflicts import ConflictResult
from server.memory.store import refusals
from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs
from tests.unit.test_memory_refusals import _Policy
from tests.unit.test_memory_set_verdict import _PEER_ID, _existing_row, _input, _peer, _wire

DELETED = "The retired phrase is copper lark"
KEPT = "Deploys happen on Thursday"


def _deletions(ch: Any, *values: Any, erasures: tuple[tuple[str, str], ...] = ()) -> None:
    """`ch` answers the refusal reads as a namespace that deleted `values` and lists
    `erasures`, the (scope_type, scope_value) of each unfinished erasure."""
    policy, plain = _Policy(*values), ch.query_all

    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if "memory_refusals" not in sql:
            return await plain(sql, params, **kw)
        rows = await policy.query_all(sql, params or {})
        if "erasure_requests" in sql:
            rows += [{"units": -1, "erasure_type": t, "erasure_value": v} for t, v in erasures]
        return rows

    ch.query_all = query_all


def _refusal(e: ValidationError) -> tuple[int, str, dict[str, Any]]:
    return e.status_code, e.code, e.extra


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["clear", "duplicate", "conflict"])
async def test_a_dry_run_of_a_deleted_text_answers_the_refusal_of_the_write(
    monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    """Fails when the dry run answers a verdict for a text the write refuses: it returned
    before the commit, the only place that read the namespace's deletions."""
    result = ConflictResult(
        verdict=verdict, peers=[] if verdict == "clear" else [_peer()], duplicate_of_id=_PEER_ID
    )
    ch, calls = _wire(monkeypatch, result)
    _deletions(ch, DELETED)
    with pytest.raises(ValidationError) as written:
        await write_mod.handle_memory_set(_input(value=DELETED))
    with pytest.raises(ValidationError) as dry:
        await write_mod.handle_memory_set(_input(value=DELETED, dry_run=True))
    assert _refusal(dry.value) == _refusal(written.value)
    assert _refusal(dry.value) == (422, "VALIDATION_FAILED", {"reason": "forgotten"})
    assert ch.inserts == [] and calls.audit == [] and calls.usage == []


@pytest.mark.asyncio
async def test_a_dry_run_of_a_text_that_contains_a_deleted_one_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check is the commit's own, so a passage refuses as it refuses the write."""
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    _deletions(ch, DELETED)
    with pytest.raises(ValidationError) as dry:
        await write_mod.handle_memory_set(
            _input(value=f"Someone said: {DELETED}. Then they left.", dry_run=True)
        )
    assert dry.value.extra == {"reason": "forgotten"}


@pytest.mark.asyncio
async def test_a_dry_run_of_a_row_that_is_not_embedded_answers_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A type no search returns takes the plain insert, whose dry run has no verdict to
    wait for. Fails when that branch answers before the check."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    _deletions(ch, DELETED)
    with pytest.raises(ValidationError) as written:
        await write_mod.handle_memory_set(_input(value=DELETED, memory_type="episodic"))
    with pytest.raises(ValidationError) as dry:
        await write_mod.handle_memory_set(
            _input(value=DELETED, memory_type="episodic", dry_run=True)
        )
    assert _refusal(dry.value) == _refusal(written.value)
    assert ch.inserts == [] and calls.check == []


@pytest.mark.asyncio
async def test_a_dry_run_of_another_text_answers_its_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    _deletions(ch, DELETED)
    out = await write_mod.handle_memory_set(_input(value=KEPT, dry_run=True))
    assert (out.conflict_verdict, out.dry_run, out.noop, out.version) == ("clear", True, True, 0)
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_a_dry_run_that_inserts_no_row_asks_nothing_of_the_deletions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A merge and a pinned rejection end the write before its commit, so the write
    answers them for a deleted text too. Fails when the dry run refuses where the write
    answers, or reads the policy for a row no insert would send."""
    merge = ConflictResult(verdict="merge", peers=[_peer()], existing_memory_id=_PEER_ID)
    ch, _ = _wire(monkeypatch, merge, existing_by_id=_existing_row())
    _deletions(ch, DELETED)
    written = await write_mod.handle_memory_set(_input(value=DELETED))
    dry = await write_mod.handle_memory_set(_input(value=DELETED, dry_run=True))
    assert (dry.conflict_verdict, written.conflict_verdict) == ("merge", "merge")

    rejected = ConflictResult(
        verdict="rejected", peers=[_peer(pinned=True)], pinned_blocker_id=_PEER_ID
    )
    ch, _ = _wire(monkeypatch, rejected)
    _deletions(ch, DELETED)
    dry = await write_mod.handle_memory_set(_input(value=DELETED, dry_run=True))
    assert dry.conflict_verdict == "rejected" and ch.inserts == []


@pytest.mark.asyncio
async def test_a_dry_run_waits_for_an_unfinished_erasure_as_the_write_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An erasure that may reach the row has not recorded its refusals yet, so neither
    call can say whether the text is refused: both answer the retryable 503."""
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    _deletions(ch, erasures=(("namespace", "personal"),))
    with pytest.raises(BackendUnavailableError) as written:
        await write_mod.handle_memory_set(_input(value=KEPT))
    with pytest.raises(BackendUnavailableError) as dry:
        await write_mod.handle_memory_set(_input(value=KEPT, dry_run=True))
    assert type(dry.value) is type(written.value) is ErasureUnfinished
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_a_refused_dry_run_counts_no_write_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`loom.memory.writes` counts writes. A dry run that answers a verdict ticks none,
    so one that answers a refusal ticks none either; the refused write ticks one."""
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    _deletions(ch, DELETED)
    ticks: list[str] = []
    monkeypatch.setattr(write_mod, "count_write", ticks.append)
    with pytest.raises(ValidationError):
        await write_mod.handle_memory_set(_input(value=DELETED, dry_run=True))
    assert ticks == []
    with pytest.raises(ValidationError):
        await write_mod.handle_memory_set(_input(value=DELETED))
    assert ticks == ["rejected"]


# --- the bulk write, which memory.import's dry run reaches ---------------------


async def _bulk(
    monkeypatch: pytest.MonkeyPatch, *values: str, dry_run: bool
) -> tuple[Any, StubCH, BatchEmbedder]:
    ch, embedder = StubCH(), BatchEmbedder()
    _deletions(ch, DELETED)
    no_delete_in_flight(monkeypatch)
    wire_stubs(monkeypatch, ch, embedder, [])
    batch = MemoryBulkSetInput(
        org="test",
        namespace="personal",
        agent="cursor",
        user_id="u",
        session_id="s",
        entries=[
            _BulkSetEntry(memory_key=f"k{i}", value=value, memory_type="semantic")
            for i, value in enumerate(values)
        ],
    )
    return await bulk_set.handle_memory_bulk_set(batch, dry_run=dry_run), ch, embedder


@pytest.mark.asyncio
async def test_a_bulk_dry_run_with_a_deleted_text_answers_the_refusal_of_the_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit refuses a whole batch for one deleted value. Fails when the dry run
    answers every entry as one the batch would write."""
    with pytest.raises(ValidationError) as written:
        await _bulk(monkeypatch, KEPT, DELETED, dry_run=False)
    with pytest.raises(ValidationError) as dry:
        await _bulk(monkeypatch, KEPT, DELETED, dry_run=True)
    assert _refusal(dry.value) == _refusal(written.value)
    assert _refusal(dry.value) == (422, "VALIDATION_FAILED", {"reason": "forgotten"})


@pytest.mark.asyncio
async def test_a_bulk_dry_run_of_other_texts_answers_each_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out, ch, _ = await _bulk(monkeypatch, KEPT, dry_run=True)
    assert [r.memory_key for r in out.written] == ["k0"] and ch.insert_calls == []


# --- the check on each authority -----------------------------------------------


@pytest.mark.asyncio
async def test_under_postgres_the_check_is_the_commits_under_its_refusal_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit takes the rows' refusal locks, which an erasure page holds exclusively,
    before it reads the policy on the same transaction. Fails when the check skips the
    locks, reads on another connection, or reads ClickHouse's policy, or when the
    commit's refusal does not leave the check with its transaction ended."""
    steps: list[tuple[str, Any, Any]] = []
    refused: list[ValidationError] = []

    @asynccontextmanager
    async def transaction() -> Any:
        steps.append(("begin", None, None))
        try:
            yield "conn"
        finally:
            steps.append(("end", None, None))

    async def lock(conn: Any, rows: Any) -> None:
        steps.append(("lock", conn, rows))

    async def check(conn: Any, rows: Any) -> None:
        steps.append(("check", conn, rows))
        if refused:
            raise refused[0]

    async def clickhouse(_ch: Any, _rows: Any) -> None:
        raise AssertionError("the Postgres authority holds the policy")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(refusals, "check_postgres", check)
    monkeypatch.setattr(refusals, "check_clickhouse", clickhouse)
    rows = [{"org": "o", "namespace": "n", "user_id": "u", "value": '"x"'}]
    whole = [
        ("begin", None, None),
        ("lock", "conn", rows),
        ("check", "conn", rows),
        ("end", None, None),
    ]
    await refusals.check_rows(object(), rows)
    assert steps == whole
    # The commit's refusal is the check's answer, and the locks go with the transaction.
    steps.clear()
    refused.append(ValidationError("refused by a previous deletion", reason="forgotten"))
    with pytest.raises(ValidationError) as answered:
        await refusals.check_rows(object(), rows)
    assert answered.value is refused[0]
    assert _refusal(answered.value) == (422, "VALIDATION_FAILED", {"reason": "forgotten"})
    assert steps == whole


@pytest.mark.asyncio
async def test_the_check_of_no_row_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dry run whose batch lands no row (every entry merged or skipped) opens no
    transaction and sends no statement."""

    def transaction() -> Any:
        raise AssertionError("no row to check")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", transaction)
    await refusals.check_rows(object(), [])
