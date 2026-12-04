from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from server.core.errors import ValidationError
from server.erasure.app import ledger_reads
from server.knowledge.api.models_worker_setup import WorkerApproveInput
from server.knowledge.app import mcp_worker_setup_approve as approve
from server.knowledge.store.pg_mcp_worker_approvals import (
    LIVE,
    SNAPSHOT,
    ApprovalKey,
    WorkerApproval,
)

_WORKER = UUID(int=3)


def _input(**fields) -> WorkerApproveInput:
    body = {
        "org": "org",
        "namespace": "team",
        "worker_id": _WORKER,
        "profile_digest": "b" * 64,
        "modes": ["live", "snapshot"],
        "expected_generation": "9007199254740993",
    }
    return WorkerApproveInput(**(body | fields))


def _apply(monkeypatch, **behaviour) -> AsyncMock:
    routes = Mock()
    monkeypatch.setattr(approve, "current_routes", lambda: routes)
    apply = AsyncMock(**behaviour)
    monkeypatch.setattr(approve, "apply_worker_approval", apply)
    return apply


@pytest.mark.asyncio
async def test_an_approval_answers_its_new_exact_generation(monkeypatch) -> None:
    apply = _apply(monkeypatch, return_value=WorkerApproval(2**53 + 3, LIVE, True, True))
    result = await approve.handle_worker_approve(_input(team_access=True))
    assert result.status == "ok" and result.approval_generation == "9007199254740995"
    (change,) = apply.await_args.args
    assert change.key == ApprovalKey("org", "team", _WORKER, "b" * 64)
    assert change.expected_generation == 2**53 + 1
    assert change.modes == LIVE | SNAPSHOT and change.team_access
    assert apply.await_args.kwargs["routes"] is approve.current_routes()
    assert apply.await_args.kwargs["not_erasing"] is approve._not_erasing


@pytest.mark.asyncio
async def test_a_stale_generation_is_told_apart_from_a_refusal(monkeypatch) -> None:
    _apply(monkeypatch, side_effect=approve.WorkerApprovalStale())
    assert (await approve.handle_worker_approve(_input())).status == "stale"
    _apply(monkeypatch, side_effect=approve.WorkerApprovalRefused())
    result = await approve.handle_worker_approve(_input())
    assert result.status == "denied" and result.approval_generation is None


@pytest.mark.asyncio
async def test_without_worker_routes_nothing_is_approved(monkeypatch) -> None:
    monkeypatch.setattr(approve, "current_routes", lambda: None)
    apply = AsyncMock()
    monkeypatch.setattr(approve, "apply_worker_approval", apply)
    assert (await approve.handle_worker_approve(_input())).status == "unavailable"
    apply.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_empty_mode_list_revokes(monkeypatch) -> None:
    apply = _apply(monkeypatch, return_value=WorkerApproval(9, 0, False, False))
    result = await approve.handle_worker_approve(_input(modes=[], expected_generation="8"))
    assert result.status == "ok" and result.approval_generation == "9"
    (change,) = apply.await_args.args
    assert change.modes == 0 and change.expected_generation == 8


@pytest.mark.asyncio
async def test_a_generation_past_the_bigint_range_is_invalid(monkeypatch) -> None:
    apply = _apply(monkeypatch)
    with pytest.raises(ValidationError):
        await approve.handle_worker_approve(_input(expected_generation=str(2**63)))
    apply.assert_not_awaited()


@pytest.mark.parametrize(
    "generation", ["", "-1", "01", "1.0", " 1", "1" * 20, 5], ids=lambda value: repr(value)
)
def test_a_generation_is_exact_decimal_text(generation) -> None:
    with pytest.raises(ValueError):
        _input(expected_generation=generation)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "erasing"),
    [
        ([], False),
        ([{"scope_type": "namespace", "scope_value": "team"}], True),
        ([{"scope_type": "namespace_list", "scope_value": '["other"]'}], False),
        ([{"scope_type": "namespace_list", "scope_value": '["other","team"]'}], True),
        ([{"scope_type": "namespace_list", "scope_value": "not json"}], True),
        ([{"scope_type": "unknown", "scope_value": ""}], True),
        ([{"scope_type": "namespace_list", "scope_value": '["other"]'}] * 100, True),
    ],
)
async def test_an_unfinished_namespace_erasure_fences_the_approval(
    monkeypatch, rows, erasing
) -> None:
    scopes = AsyncMock(return_value=rows)
    monkeypatch.setattr(ledger_reads.pg_ledger, "open_namespace_scopes_on", scopes)
    conn = object()
    assert await approve._not_erasing("org", "team", "alice", conn) is not erasing
    scopes.assert_awaited_once_with(conn, "org", "team", 100)


@pytest.mark.asyncio
async def test_the_erasure_read_runs_on_the_approval_transaction() -> None:
    conn = Mock(fetch=AsyncMock(return_value=[]))
    assert not await ledger_reads.namespace_erasure_open_on(conn, "org", "team")
    query, *args = conn.fetch.await_args.args
    assert "completed_at IS NULL AND abandoned_at IS NULL" in query
    assert "scope_type <> 'user_id'" in query
    assert args == ["org", "team", 100]
