"""memory.promote refuses a row whose timer anonymizes it: loom.shared has no expiry
column, so the promoted copy would carry no timer. A row whose timer tombstones or demotes
it, and a row with no timer, is promoted as before."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException

from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryPromoteInput
from server.memory.app import promote
from server.memory.store import MemoryRow, shared

_DUE = datetime(2099, 1, 1, tzinfo=UTC)


def _row(**timer: Any) -> MemoryRow:
    return MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="the customer's home address",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=datetime(2026, 9, 12, tzinfo=UTC),
        **{"expires_at": None, **timer},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("due", [_DUE, _DUE - timedelta(days=36500)], ids=["ahead", "past"])
async def test_promoting_a_row_with_an_anonymize_timer_is_refused_before_anything_is_written(
    monkeypatch: pytest.MonkeyPatch, due: datetime
) -> None:
    """A row that carries a timer whose action is `anonymize`, due later or already past:
    the call answers 422 `ANONYMIZE_EXPIRY_PROMOTION_REFUSED` and writes no shared row
    and no shared embedding. Fails when such a row is copied to the shared layer."""
    writes: list[Any] = []

    async def _get(*_a: Any, **_k: Any) -> MemoryRow:
        return _row(expires_at=due, on_expire="anonymize")

    async def _write(*a: Any, **_k: Any) -> None:
        writes.append(a)

    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    monkeypatch.setattr(shared, "insert_shared_row", _write)
    monkeypatch.setattr(shared, "insert_shared_embedding", _write)
    with pytest.raises(HTTPException) as e:
        await promote.handle_memory_promote(
            MemoryPromoteInput(org="o", namespace="n", agent="a", memory_key="k")
        )
    assert e.value.status_code == 422
    assert e.value.detail["code"] == "ANONYMIZE_EXPIRY_PROMOTION_REFUSED"
    assert "clear_expiry" in e.value.detail["message"]
    assert writes == []


@pytest.mark.parametrize(
    "timer",
    [
        {},
        {"expires_at": _DUE},
        {"expires_at": _DUE, "on_expire": "tombstone"},
        {"expires_at": _DUE, "on_expire": "demote"},
        # A stored action with no timer expires nothing.
        {"on_expire": "anonymize"},
    ],
    ids=["no-timer", "default-action", "tombstone", "demote", "action-without-a-timer"],
)
def test_a_row_whose_timer_does_not_anonymize_it_is_not_refused(timer: dict[str, Any]) -> None:
    """The refusal is for a timer that anonymizes: a row with no timer, with a timer whose
    action tombstones or demotes, or with a stored action and no timer passes the check
    the shared layer's other refusals share."""
    promote._refuse_unshareable(_row(**timer))
