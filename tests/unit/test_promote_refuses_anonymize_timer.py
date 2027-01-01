"""memory.promote refuses a row that carries an expiry whose action is `anonymize`:
loom.shared has no expiry column, so a copy could not carry it. A row whose expiry
tombstones or demotes it, and a row with no expiry, is promoted as before. The refusal
answers before the shared layer is read or anything is embedded, and after the refusals
that read nothing of the shared layer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.errors import DefinitionPromotionRefusedError, LabelledCopyRefusedError
from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryPromoteInput
from server.memory.app import promote
from server.memory.store import MemoryRow, shared

_DUE = datetime(2099, 1, 1, tzinfo=UTC)
_ANONYMIZES: dict[str, Any] = {"expires_at": _DUE, "on_expire": "anonymize"}


def _row(**columns: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": "a note",
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "created_at": datetime(2026, 9, 12, tzinfo=UTC),
        "expires_at": None,
    }
    return MemoryRow(**{**base, **columns})


async def _promoted(monkeypatch: pytest.MonkeyPatch, row: MemoryRow) -> None:
    """Promote `row` with every step past the refusals made to fail the case: the
    embedder, the promotion's admission and each insert into the shared layer."""

    async def _get(*_a: Any, **_k: Any) -> MemoryRow:
        return row

    def _step(name: str) -> Any:
        def reach(*_a: Any, **_k: Any) -> Any:
            raise AssertionError(f"the promotion reached {name}")

        return reach

    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    monkeypatch.setattr(promote, "get_embedder", _step("the embedder"))
    monkeypatch.setattr(promote, "_promotion_admission", _step("the admission"))
    monkeypatch.setattr(shared, "insert_shared_row", _step("a shared row"))
    monkeypatch.setattr(shared, "insert_shared_embedding", _step("a shared embedding"))
    await promote.handle_memory_promote(
        MemoryPromoteInput(org="o", namespace="n", agent="a", memory_key=row.memory_key)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("due", [_DUE, _DUE - timedelta(days=36500)], ids=["ahead", "past"])
async def test_a_row_whose_expiry_anonymizes_it_is_refused_before_the_shared_layer_is_reached(
    monkeypatch: pytest.MonkeyPatch, due: datetime
) -> None:
    """A row that carries an expiry whose action is `anonymize`, due later or already
    past: the call answers 422 `ANONYMIZE_EXPIRY_PROMOTION_REFUSED` with a message that
    names no step to take, before the embedder, the promotion's admission or an insert is
    reached. Fails when such a row is copied to the shared layer, or when the refusal
    answers after a read of it."""
    with pytest.raises(HTTPException) as e:
        await _promoted(monkeypatch, _row(expires_at=due, on_expire="anonymize"))
    assert e.value.status_code == 422
    assert e.value.detail["code"] == "ANONYMIZE_EXPIRY_PROMOTION_REFUSED"
    assert e.value.detail["message"] == (
        "memory.promote refuses a row whose expiry anonymizes it: shared memory carries no expiry."
    )


@pytest.mark.asyncio
async def test_a_high_row_with_such_an_expiry_answers_as_any_high_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `high` row is refused for its sensitivity whatever its expiry: the refusal of
    its class answers first. Fails when a `high` row that carries an `anonymize` expiry
    answers the expiry's code."""
    with pytest.raises(HTTPException) as e:
        await _promoted(monkeypatch, _row(sensitivity="high", **_ANONYMIZES))
    assert e.value.detail["code"] == "HIGH_SENSITIVITY_PROMOTION_REFUSED"


@pytest.mark.asyncio
async def test_a_labelled_row_with_such_an_expiry_answers_as_any_labelled_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A labelled row is refused as a copy out of its label whatever its expiry. Fails
    when a labelled row that carries an `anonymize` expiry answers the expiry's code."""
    with pytest.raises(LabelledCopyRefusedError):
        await _promoted(monkeypatch, _row(label_set_id=7, **_ANONYMIZES))


@pytest.mark.asyncio
async def test_a_definition_with_such_an_expiry_answers_its_own_refusal_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A definition is promoted only from its namespace-wide row. One stored under an
    agent's own identity that also carries an `anonymize` expiry answers the definition's
    refusal, which stands whatever is done about the expiry. Fails when the expiry's
    refusal answers first, for a row that stays refused once the expiry is gone."""
    row = _row(memory_type="definition", memory_key="definition/churn", **_ANONYMIZES)
    with pytest.raises(DefinitionPromotionRefusedError):
        await _promoted(monkeypatch, row)


@pytest.mark.parametrize(
    "expiry",
    [
        {},
        {"expires_at": _DUE},
        {"expires_at": _DUE, "on_expire": "tombstone"},
        {"expires_at": _DUE, "on_expire": "demote"},
        # A stored action with no expiry removes nothing.
        {"on_expire": "anonymize"},
    ],
    ids=["no-expiry", "default-action", "tombstone", "demote", "action-without-an-expiry"],
)
def test_a_row_whose_expiry_does_not_anonymize_it_is_not_refused(expiry: dict[str, Any]) -> None:
    """The refusal is for an expiry that anonymizes: a row with no expiry, with one whose
    action tombstones or demotes, or with a stored action and no expiry passes it and the
    shared layer's other refusals."""
    row = _row(**expiry)
    promote._refuse_unshareable(row)
    promote._refuse_anonymize_expiry(row)
