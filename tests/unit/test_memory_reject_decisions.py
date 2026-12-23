"""memory.reject of a decision the decision extractor mined is refused before any write
(`reason: use_decision_review`): decision.review marks it wrong, with a record of who
marked it and its quote refused. A recorded decision and any other row reject as before,
and every reject stamps `updated_at`. A reason is at most 512 characters."""

from __future__ import annotations

from datetime import datetime

import pydantic
import pytest

from server.core.errors import ValidationError
from server.memory.api.models_lifecycle import MemoryRejectInput
from server.memory.app.ops import handle_memory_reject
from server.memory.domain.review_copy import ERROR_COPY
from server.memory.store import lifecycle
from tests.unit.test_status_mirror import _RejectCH, _wire_sessions

AT = datetime(2026, 11, 3, 12, 0, 5)


async def test_an_extractor_decision_is_refused_before_any_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _RejectCH()
    _wire_sessions(monkeypatch, ch)
    with pytest.raises(ValidationError) as e:
        await handle_memory_reject(
            MemoryRejectInput(
                org="o", namespace="n", agent="loom-decisions", user_id="-", memory_key="home"
            )
        )
    assert e.value.to_detail()["reason"] == "use_decision_review"
    assert str(e.value) == ERROR_COPY["use_decision_review"]
    assert ch.inserts == []


async def test_any_other_row_rejects_with_updated_at_stamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lifecycle, "written_now", lambda: AT)
    ch = _RejectCH()
    _wire_sessions(monkeypatch, ch)
    # The extractor's agent under a person's user id is no extractor row.
    for agent, user in (("a", "u"), ("loom-decisions", "alice")):
        ch.inserts.clear()
        out = await handle_memory_reject(
            MemoryRejectInput(org="o", namespace="n", agent=agent, user_id=user, memory_key="home")
        )
        assert out.rejected is True
        mems = [r for table, rows in ch.inserts if table == "loom.memory" for r in rows]
        assert mems and {(r["status"], r["updated_at"]) for r in mems} == {("rejected", AT)}


async def test_a_reason_is_stored_up_to_512_characters_and_a_longer_one_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reason past 512 characters reaches the write, or when one of 512 is
    not stored whole as the row's `rejection_reason`: the bound `memory.proposal_decide`
    puts on the reason it stores in the same column."""
    ch = _RejectCH()
    _wire_sessions(monkeypatch, ch)
    who = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "memory_key": "home"}
    with pytest.raises(pydantic.ValidationError) as refused:
        MemoryRejectInput(**who, rejection_reason="x" * 513)
    [error] = refused.value.errors()
    assert (error["loc"], error["type"]) == (("rejection_reason",), "string_too_long")
    reason = "y" * 512
    out = await handle_memory_reject(MemoryRejectInput(**who, rejection_reason=reason))
    assert out.rejected is True
    mems = [r for table, rows in ch.inserts if table == "loom.memory" for r in rows]
    assert mems and {r["rejection_reason"] for r in mems} == {reason}
