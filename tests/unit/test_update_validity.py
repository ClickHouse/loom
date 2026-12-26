"""The span `memory.update` and `memory.update_by_id` write: a bound the call sends, else the
row's own, normalised as the DateTime column holds it, and refused when empty or out of range."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError as ModelValidationError

from server.core.errors import ValidationError
from server.memory.api.models_crud import MemoryUpdateByIdInput, MemoryUpdateInput
from server.memory.app import update
from server.memory.store import MemoryRow


def revised_validity(input: Any, existing: Any) -> tuple[Any, Any]:
    """The overrides the helper gives, as a (valid_at, valid_to) pair."""
    span = update.revised_validity(input, existing)
    return span["valid_at"], span["valid_to"]


START = datetime(2024, 1, 1, 12, 0, 0)
END = datetime(2025, 6, 1, 0, 0, 0)

_BY_KEY = {"org": "test", "namespace": "personal", "memory_key": "deploy_day"}
_BY_ID = {"org": "test", "memory_id": "22222222-2222-2222-2222-222222222222"}


def _row(**validity: Any) -> MemoryRow:
    return MemoryRow(
        memory_id="22222222-2222-2222-2222-222222222222",
        org="test",
        namespace="personal",
        agent="cursor",
        user_id="-",
        session_id="-",
        memory_key="deploy_day",
        memory_type="semantic",
        value="Deploys happen on Tuesday",
        confidence=0.8,
        version=100,
        pinned=False,
        created_at=datetime(2023, 1, 1),
        expires_at=None,
        **validity,
    )


def _input(model: type, **sent: Any) -> Any:
    return model(**(_BY_KEY if model is MemoryUpdateInput else _BY_ID), **sent)


BOTH = pytest.mark.parametrize("model", [MemoryUpdateInput, MemoryUpdateByIdInput])


@BOTH
def test_sending_none_of_the_fields_keeps_the_row_as_it_is(model: type) -> None:
    # Even a time the column could not hold is returned as the row has it.
    held = _row(valid_at=START.replace(microsecond=5), valid_to=END)
    assert revised_validity(_input(model), held) == (held.valid_at, held.valid_to)
    assert revised_validity(_input(model), _row()) == (None, None)


@BOTH
def test_valid_to_alone_keeps_valid_at(model: type) -> None:
    out = revised_validity(_input(model, valid_to=END), _row(valid_at=START))
    assert out == (START, END)


@BOTH
def test_valid_to_alone_on_a_row_with_no_start_leaves_the_start_unset(model: type) -> None:
    assert revised_validity(_input(model, valid_to=END), _row()) == (None, END)


@BOTH
def test_valid_at_alone_keeps_valid_to(model: type) -> None:
    out = revised_validity(_input(model, valid_at=START), _row(valid_to=END))
    assert out == (START, END)


@BOTH
def test_both_bounds_replace_the_row_s(model: type) -> None:
    held = _row(valid_at=datetime(2020, 1, 1), valid_to=datetime(2021, 1, 1))
    assert revised_validity(_input(model, valid_at=START, valid_to=END), held) == (START, END)


@BOTH
def test_clear_valid_to_reopens_and_keeps_valid_at(model: type) -> None:
    out = revised_validity(_input(model, clear_valid_to=True), _row(valid_at=START, valid_to=END))
    assert out == (START, None)


@BOTH
def test_clear_valid_to_beside_a_new_start_sets_the_start_and_no_end(model: type) -> None:
    held = _row(valid_at=datetime(2020, 1, 1), valid_to=END)
    out = revised_validity(_input(model, valid_at=START, clear_valid_to=True), held)
    assert out == (START, None)


@BOTH
def test_an_offset_is_converted_to_the_utc_instant(model: type) -> None:
    plus_two = timezone(timedelta(hours=2))
    sent = datetime(2025, 6, 1, 2, 0, 0, tzinfo=plus_two)
    assert revised_validity(_input(model, valid_to=sent), _row()) == (None, END)
    # The same instant sent as UTC lands the same.
    utc = datetime(2025, 6, 1, 0, 0, 0, tzinfo=UTC)
    assert revised_validity(_input(model, valid_to=utc), _row()) == (None, END)


@BOTH
def test_a_date_only_string_is_that_day_at_midnight_utc(model: type) -> None:
    out = revised_validity(_input(model, valid_to="2025-06-01"), _row())
    assert out == (None, END)
    assert out[1] is not None and out[1].tzinfo is None


@BOTH
def test_microseconds_are_cut_to_the_second(model: type) -> None:
    sent = datetime(2025, 6, 1, 0, 0, 0, 999_999)
    assert revised_validity(_input(model, valid_to=sent), _row()) == (None, END)


@BOTH
def test_a_stored_bound_is_returned_as_the_column_holds_it(model: type) -> None:
    held = _row(valid_at=START.replace(tzinfo=UTC, microsecond=7))
    assert revised_validity(_input(model, valid_to=END), held) == (START, END)


@BOTH
def test_an_end_that_equals_the_start_is_refused(model: type) -> None:
    with pytest.raises(ValidationError) as e:
        revised_validity(_input(model, valid_to=START), _row(valid_at=START))
    assert "2024-01-01T12:00:00Z" in e.value.message and e.value.extra["field"] == "valid_to"


@BOTH
def test_an_end_before_the_stored_start_is_refused(model: type) -> None:
    with pytest.raises(ValidationError, match="the span is empty"):
        revised_validity(_input(model, valid_to=datetime(2023, 1, 1)), _row(valid_at=START))


@BOTH
def test_the_last_second_the_column_holds_is_kept_and_the_next_refused(model: type) -> None:
    # The bounds the guide names: 2^32 seconds after the epoch is the first refused.
    last = datetime(2106, 2, 7, 6, 28, 15, tzinfo=UTC)
    assert revised_validity(_input(model, valid_to=last), _row()) == (
        None,
        last.replace(tzinfo=None),
    )
    with pytest.raises(ValidationError, match="between 1970 and 2106") as e:
        revised_validity(_input(model, valid_to=last + timedelta(seconds=1)), _row())
    assert e.value.extra["field"] == "valid_to"
    first = datetime(1970, 1, 1, tzinfo=UTC)
    assert revised_validity(_input(model, valid_at=first), _row()) == (
        first.replace(tzinfo=None),
        None,
    )


@BOTH
def test_a_start_after_the_stored_end_is_refused(model: type) -> None:
    with pytest.raises(ValidationError, match="the span is empty") as e:
        revised_validity(_input(model, valid_at=datetime(2026, 1, 1)), _row(valid_to=END))
    # The call sent only the start, so the refusal names it.
    assert e.value.extra["field"] == "valid_at"


@BOTH
def test_the_refusal_compares_the_instants_not_the_offsets(model: type) -> None:
    # 14:00+02:00 is 12:00 UTC: the start's own instant.
    sent = datetime(2024, 1, 1, 14, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    with pytest.raises(ValidationError):
        revised_validity(_input(model, valid_to=sent), _row(valid_at=START))


@BOTH
def test_a_future_end_is_allowed(model: type) -> None:
    future = datetime(2099, 1, 1, tzinfo=UTC)
    out = revised_validity(_input(model, valid_to=future), _row(valid_at=START))
    assert out[1] == future.replace(tzinfo=None)


@BOTH
@pytest.mark.parametrize("field", ["valid_at", "valid_to"])
@pytest.mark.parametrize("sent", [datetime(2200, 1, 1), datetime(1969, 12, 31)])
def test_a_bound_the_column_cannot_hold_is_refused(model: type, field: str, sent: datetime) -> None:
    with pytest.raises(ValidationError, match="between 1970 and 2106") as e:
        revised_validity(_input(model, **{field: sent}), _row())
    assert e.value.extra["field"] == field


@BOTH
def test_an_end_with_clear_valid_to_is_refused_by_the_model(model: type) -> None:
    with pytest.raises(ModelValidationError, match="not both"):
        _input(model, valid_to=END, clear_valid_to=True)


@BOTH
def test_clear_valid_to_alone_and_defaults_build(model: type) -> None:
    assert _input(model, clear_valid_to=True).clear_valid_to is True
    bare = _input(model)
    assert (bare.valid_at, bare.valid_to, bare.clear_valid_to) == (None, None, False)
