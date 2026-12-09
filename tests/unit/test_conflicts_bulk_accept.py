"""Current resolver suggestions can be accepted in a bounded, partial batch."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from server.memory.api.models_conflicts import (
    ConflictsBulkAcceptInput,
    ConflictsResolveOutput,
)


def _audit_record(memory_id: str, peer_id: str, sha_a: str, sha_b: str) -> dict[str, object]:
    from server.observability.audit import audit_row

    subject = {
        "memory_id": memory_id,
        "content_sha256": sha_a,
        "model": "fixed-test-judge",
        "prompt_version": "v3",
        "pairs": [
            {
                "peer_id": peer_id,
                "action": "flag",
                "verdict": "update",
                "confidence": 0.99,
                "same_entity": True,
                "same_attribute": True,
                "memory_sha256": sha_a,
                "peer_sha256": sha_b,
            }
        ],
    }
    return audit_row(
        "memory.conflict_resolver",
        "org",
        "ns",
        "process:loom",
        subject,
        ts=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _item(
    record: dict[str, object], memory_id: str, peer_id: str, sha_a: str, sha_b: str
) -> dict[str, str]:
    return {
        "memory_id": memory_id,
        "peer_id": peer_id,
        "memory_sha256": sha_a,
        "peer_sha256": sha_b,
        "suggestion_hash": str(record["row_hash"]),
    }


def test_bulk_accept_input_is_bounded() -> None:
    with pytest.raises(ValidationError):
        ConflictsBulkAcceptInput(
            org="o",
            namespace="n",
            items=[
                {
                    "memory_id": str(i),
                    "peer_id": "peer",
                    "memory_sha256": "a" * 64,
                    "peer_sha256": "b" * 64,
                    "suggestion_hash": "c" * 64,
                }
                for i in range(101)
            ],
        )


def test_bulk_accept_is_admin_only_and_hidden_from_mcp() -> None:
    from server.memory.api.ops_conflicts import conflicts_bulk_accept
    from server.operations.base import Role
    from server.operations.reach import mcp_reach

    assert conflicts_bulk_accept.required_role == Role.ADMIN
    assert not mcp_reach("conflicts.bulk_accept")


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_first", [False, True])
async def test_stale_suggestion_does_not_consume_current_pair(
    monkeypatch, stale_first: bool
) -> None:
    from server.memory.app import conflicts_ops

    current = _item({"row_hash": "c" * 64}, "winner", "loser", "a" * 64, "b" * 64)
    stale = {**current, "suggestion_hash": "d" * 64}
    ordered = [stale, current, current] if stale_first else [current, stale, current]
    checked: list[str] = []

    async def accept(_input, item, _mark_write_started):
        checked.append(item.suggestion_hash)
        return conflicts_ops._bulk_accept_result(
            item, "resolved" if item.suggestion_hash == "c" * 64 else "stale"
        )

    monkeypatch.setattr(conflicts_ops, "_accept_bulk_item", accept)
    output = await conflicts_ops.handle_conflicts_bulk_accept(
        ConflictsBulkAcceptInput(org="o", namespace="n", items=ordered)
    )
    assert [item.status for item in output.results] == (
        ["stale", "resolved", "failed"] if stale_first else ["resolved", "failed", "failed"]
    )
    assert checked == (["d" * 64, "c" * 64] if stale_first else ["c" * 64])


@pytest.mark.asyncio
async def test_candidate_error_does_not_hide_a_later_current_suggestion(monkeypatch) -> None:
    from server.memory.app import conflicts_ops

    current = _item({"row_hash": "c" * 64}, "winner", "loser", "a" * 64, "b" * 64)
    stale = {**current, "suggestion_hash": "d" * 64}

    async def accept(_input, item, _mark_write_started):
        if item.suggestion_hash == "d" * 64:
            raise OSError("temporary lookup failure")
        return conflicts_ops._bulk_accept_result(item, "resolved")

    monkeypatch.setattr(conflicts_ops, "_accept_bulk_item", accept)
    output = await conflicts_ops.handle_conflicts_bulk_accept(
        ConflictsBulkAcceptInput(org="o", namespace="n", items=[stale, current, current])
    )
    assert [item.status for item in output.results] == ["failed", "resolved", "failed"]
    assert output.results[2].reason == "Duplicate item"


@pytest.mark.asyncio
async def test_failed_settlement_does_not_retry_the_pair(monkeypatch) -> None:
    from server.memory.app import conflicts_ops

    current = _item({"row_hash": "c" * 64}, "winner", "loser", "a" * 64, "b" * 64)
    attempts = 0

    async def accept(_input, _item, mark_write_started):
        nonlocal attempts
        attempts += 1
        mark_write_started()
        raise OSError("post-settlement notification failed")

    monkeypatch.setattr(conflicts_ops, "_accept_bulk_item", accept)
    output = await conflicts_ops.handle_conflicts_bulk_accept(
        ConflictsBulkAcceptInput(org="o", namespace="n", items=[current, current])
    )
    assert attempts == 1
    assert [item.status for item in output.results] == ["failed", "failed"]
    assert output.results[1].reason == "Duplicate item"


@pytest.mark.parametrize("mode", ["no_delete", "read_only"])
def test_bulk_accept_rechecks_loser_deletion_lock_at_write_fence(mode: str) -> None:
    from server.memory.app.conflicts_ops import _bulk_loser_is_locked

    loser = SimpleNamespace(memory_id="loser", lock_mode=mode, lock_until=None)
    assert _bulk_loser_is_locked(loser, "winner")


@pytest.mark.asyncio
@pytest.mark.parametrize("relabelled", ["winner", "loser"])
async def test_bulk_settlement_refuses_a_head_relabelled_after_review(monkeypatch, relabelled):
    from server.memory.api.models_conflicts import ConflictsResolveInput
    from server.memory.app import conflicts_ops
    from server.memory.store import conflicts as conflicts_repo

    winner = SimpleNamespace(
        memory_id="winner",
        pinned=False,
        sensitivity="",
        status="conflicted",
        conflict_with=["loser"],
    )
    loser = SimpleNamespace(
        memory_id="loser",
        pinned=False,
        sensitivity="",
        status="conflicted",
        conflict_with=["winner"],
    )

    async def head(*args):
        return winner

    async def sides(*args):
        return winner, [loser], ["loser"]

    async def settle(*args, skip, **kwargs):
        # The sweep lands after the pair was checked, before the write reads it.
        (winner if relabelled == "winner" else loser).sensitivity = "high"
        assert skip(winner if relabelled == "winner" else loser)
        return None

    monkeypatch.setattr(conflicts_ops, "_head", head)
    monkeypatch.setattr(conflicts_ops, "_sides", sides)
    monkeypatch.setattr(conflicts_repo, "settle", settle)
    protected: set[str] = set()
    result = await conflicts_ops.handle_conflicts_resolve(
        ConflictsResolveInput(
            org="o", namespace="n", memory_id="winner", peer_id="loser", decision="revise"
        ),
        expected_sha256={"winner": "a", "loser": "b"},
        write_fence_protected=protected,
    )
    assert not result.resolved
    assert protected == {relabelled}


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup_fails", [False, True])
async def test_bulk_accept_resolves_current_item_and_returns_stale_for_changed_suggestion(
    monkeypatch: pytest.MonkeyPatch,
    lookup_fails: bool,
) -> None:
    import server.memory.store as memory_repo
    from server.memory.api.models_conflicts import ConflictsResolveInput
    from server.memory.app import conflict_resolver as resolver
    from server.memory.app import conflicts_ops
    from server.memory.store import conflicts as conflicts_repo
    from server.memory.store import key_write_lock
    from server.observability import audit

    sha_a, sha_b = "a" * 64, "b" * 64
    record = _audit_record("winner", "loser", sha_a, sha_b)
    loser_record = _audit_record("other", "peer", "d" * 64, "e" * 64)
    changed_record = _audit_record("changed-winner", "changed-loser", "f" * 64, "e" * 64)
    records = {
        ("winner", "loser"): record,
        ("other", "peer"): loser_record,
        ("changed-winner", "changed-loser"): changed_record,
    }

    lookup_attempts = 0
    winner_lookups = 0

    async def latest_audit(org: str, ns: str, mid: str, peer: str):
        nonlocal lookup_attempts, winner_lookups
        if {mid, peer} == {"winner", "loser"}:
            winner_lookups += 1
            if lookup_fails and winner_lookups == 1:
                raise OSError("first candidate lookup unavailable")
        if {mid, peer} == {"other", "peer"}:
            lookup_attempts += 1
            if not lookup_fails:
                return None
        if lookup_fails and {mid, peer} == {"other", "peer"}:
            raise OSError("audit lookup unavailable")
        return records.get((mid, peer))

    monkeypatch.setattr(conflicts_repo, "latest_resolver_pair_audit", latest_audit)
    rows = {
        "winner": SimpleNamespace(
            memory_id="winner",
            namespace="ns",
            agent="a",
            user_id="u",
            session_id="s",
            memory_key="k1",
            content_sha256=sha_a,
            status="conflicted",
            conflict_with=["loser"],
            pinned=False,
            sensitivity="",
            tombstoned_at=None,
            version=1,
            valid_at=None,
        ),
        "loser": SimpleNamespace(
            memory_id="loser",
            namespace="ns",
            agent="a",
            user_id="u",
            session_id="s",
            memory_key="k2",
            content_sha256=sha_b,
            status="conflicted",
            conflict_with=["winner"],
            pinned=False,
            sensitivity="",
            tombstoned_at=None,
            version=1,
            valid_at=None,
        ),
        "changed-winner": SimpleNamespace(
            memory_id="changed-winner",
            namespace="ns",
            agent="a",
            user_id="u",
            session_id="s",
            memory_key="k3",
            content_sha256="f" * 64,
            status="conflicted",
            conflict_with=["changed-loser"],
            pinned=False,
            sensitivity="",
            tombstoned_at=None,
            version=2,
            valid_at=None,
        ),
        "changed-loser": SimpleNamespace(
            memory_id="changed-loser",
            namespace="ns",
            agent="a",
            user_id="u",
            session_id="s",
            memory_key="k4",
            content_sha256="e" * 64,
            status="conflicted",
            conflict_with=["changed-winner"],
            pinned=False,
            sensitivity="",
            tombstoned_at=None,
            version=1,
            valid_at=None,
        ),
    }
    rows["other"] = SimpleNamespace(
        **{**vars(rows["winner"]), "memory_id": "other", "memory_key": "k5"}
    )
    rows["peer"] = SimpleNamespace(
        **{**vars(rows["loser"]), "memory_id": "peer", "memory_key": "k6"}
    )
    monkeypatch.setattr(
        memory_repo, "get_by_id", lambda memory_id, **kwargs: _async_value(rows.get(memory_id))
    )

    async def assertion_order(org: str, ns: str, pair_rows: list[object]):
        return resolver.AssertionOrder({str(r.memory_id): (1, 1) for r in pair_rows}, [])

    monkeypatch.setattr(resolver, "_assertion_order", assertion_order)
    monkeypatch.setattr(resolver, "_undone", lambda *args: False)
    monkeypatch.setattr(resolver.queue, "under_erasure", lambda org: _async_value(False))

    @asynccontextmanager
    async def no_lease(*_key: str) -> AsyncIterator[None]:
        if _key[-1] == "k3":
            # A later reverse verdict lands before acceptance obtains the first lock.
            records[("changed-winner", "changed-loser")] = _audit_record(
                "changed-loser", "changed-winner", "e" * 64, "f" * 64
            )
        yield

    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", no_lease)
    called: list[tuple[ConflictsResolveInput, dict[str, str] | None]] = []

    async def resolve(
        inp: ConflictsResolveInput,
        *,
        expected_sha256: dict[str, str] | None = None,
        write_fence_locked: set[str] | None = None,
        write_fence_protected: set[str] | None = None,
    ) -> ConflictsResolveOutput:
        assert write_fence_locked == set()
        assert write_fence_protected == set()
        called.append((inp, expected_sha256))
        return ConflictsResolveOutput(
            resolved=True, decision="revise", affected_memory_ids=[inp.peer_id or ""]
        )

    monkeypatch.setattr(conflicts_ops, "handle_conflicts_resolve", resolve)
    monkeypatch.setattr(audit, "emit", _audit_emit)
    out = await conflicts_ops.handle_conflicts_bulk_accept(
        ConflictsBulkAcceptInput(
            org="org",
            namespace="ns",
            items=[
                {**_item(record, "winner", "loser", sha_a, sha_b), "suggestion_hash": "0" * 64},
                _item(record, "winner", "loser", sha_a, sha_b),
                _item(record, "winner", "loser", sha_a, sha_b),
                _item(loser_record, "other", "peer", "d" * 64, "e" * 64),
                _item(changed_record, "changed-winner", "changed-loser", "f" * 64, "e" * 64),
            ],
        )
    )

    assert [r.status for r in out.results] == [
        "failed" if lookup_fails else "stale",
        "resolved",
        "failed",
        "failed" if lookup_fails else "stale",
        "stale",
    ]
    assert (out.requested, out.resolved, out.stale, out.failed) == (
        5,
        1,
        1 if lookup_fails else 3,
        3 if lookup_fails else 1,
    )
    assert len(called) == 1
    assert lookup_attempts == 1
    assert out.results[4].reason == "Resolver suggestion changed"
    assert called[0][0].decision == "revise" and called[0][0].peer_id == "loser"
    assert called[0][1] == {"winner": sha_a, "loser": sha_b}


async def _async_value(value):
    return value


async def _audit_emit(*args, **kwargs):
    return "hash"
