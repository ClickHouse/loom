"""The transport refuses a time field an op cannot answer for, by name, before the
handler runs: an op that ignored it would answer about today."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.errors import PastTimeUnsupportedError, ValidationError
from server.memory.app import past_time
from server.operations.registry import ALL_OPERATIONS
from server.transport import arg_check

K = "2030-01-01T00:00:00Z"


def _op(name: str) -> Any:
    return next(op for op in ALL_OPERATIONS if op.name == name)


def _fields(op: Any) -> set[str]:
    return set(getattr(op.input_model, "model_fields", {}))


def test_an_op_with_no_time_field_refuses_one_by_name() -> None:
    op = _op("context.pack")
    out = arg_check.past_time_refusal(op, {"org": "o", "task": "t", "known_as_of": K})
    assert out is not None
    assert out["code"] == "PAST_TIME_UNSUPPORTED" and out["unsupported_args"] == ["known_as_of"]
    assert "context.pack" in out["message"] and "known_as_of" in out["message"]
    assert arg_check.named_argument_error(op, {"org": "o", "task": "t", "as_of": K}) is not None


def test_a_null_time_field_is_not_a_time_field() -> None:
    op = _op("context.pack")
    assert arg_check.past_time_refusal(op, {"org": "o", "known_as_of": None}) is None
    assert arg_check.past_time_refusal(op, {"org": "o", "task": "t"}) is None


def test_an_op_that_has_the_field_is_not_refused() -> None:
    op = _op("memory.get")
    body = {"org": "o", "namespace": "n", "memory_key": "k", "known_as_of": K, "as_of": K}
    assert arg_check.past_time_refusal(op, body) is None


def test_the_three_point_reads_take_both_time_fields() -> None:
    for name in ("memory.get", "memory.get_by_id", "memory.bulk_get"):
        assert {"known_as_of", "as_of", "stated_dates_only"} <= _fields(_op(name)), name
    assert "version" in _fields(_op("memory.get"))


def test_every_op_without_a_time_field_refuses_it() -> None:
    """The guard reads the registry: an op added with no time field refuses one, and
    no op lets one through to a handler that would ignore it."""
    unguarded = []
    for op in ALL_OPERATIONS:
        config = getattr(op.input_model, "model_config", {})
        if config.get("extra") == "allow":
            continue  # a model that takes any field names its own
        for field in arg_check.PAST_TIME_FIELDS:
            refused = arg_check.past_time_refusal(op, {field: K})
            if (field in _fields(op)) == (refused is not None):
                unguarded.append((op.name, field))
    assert unguarded == []


def test_the_refusal_is_a_validation_error_with_its_own_code() -> None:
    assert issubclass(PastTimeUnsupportedError, ValidationError)
    assert PastTimeUnsupportedError.code == "PAST_TIME_UNSUPPORTED"
    assert PastTimeUnsupportedError("x").status_code == 422


def test_a_time_field_with_a_field_of_todays_read_is_refused() -> None:
    for extra in ("follow", "if_version", "include_recall_breakdown"):
        with pytest.raises(PastTimeUnsupportedError, match=extra):
            past_time.instants_of("memory.get", known_as_of=_at(), as_of=None, todays={extra: True})
        unset = past_time.instants_of(
            "memory.get", known_as_of=_at(), as_of=None, todays={extra: False}
        )
        assert unset is not None and unset.clock == "record"


def test_stated_dates_only_needs_a_time_field() -> None:
    with pytest.raises(ValidationError):
        past_time.instants_of("memory.get", known_as_of=None, as_of=None, stated_dates_only=True)
    assert past_time.instants_of("memory.get", known_as_of=None, as_of=None) is None


def _at() -> Any:
    from datetime import UTC, datetime, timedelta

    return datetime.now(UTC) - timedelta(hours=1)


def test_memory_get_takes_the_version_as_a_decimal_string() -> None:
    """A version stamp is epoch nanoseconds, above 2^53, which a JavaScript number
    rounds: the field takes the decimal string `version_text` carries, and its schema
    says so, so a generated client types it as a number or a string."""
    from pydantic import ValidationError

    from server.memory.api.models_crud import MemoryGetInput

    identity = {"org": "o", "namespace": "ns", "agent": "a", "memory_key": "k"}
    stamp = 1_796_545_707_000_000_001
    assert MemoryGetInput(**identity, version=str(stamp)).version == stamp
    assert MemoryGetInput(**identity, version=stamp).version == stamp
    assert MemoryGetInput(**identity).version is None
    kinds = {
        option.get("type")
        for option in MemoryGetInput.model_json_schema()["properties"]["version"]["anyOf"]
    }
    assert kinds == {"integer", "string", "null"}
    for bad in ("-1", "1e3", "12 ", "", str(2**64), -1):
        with pytest.raises(ValidationError):
            MemoryGetInput(**identity, version=bad)
