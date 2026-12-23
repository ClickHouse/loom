"""`memory.record.write`'s `if_record_version`: checked against the key's active record the
caller is served, so a record it is not served reads as none."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError as ModelError

from server.core.errors import PreconditionFailedError
from server.memory.api.models_records import MemoryRecordWriteInput
from server.memory.app import records
from server.memory.domain import labels as rules
from server.memory.store.records import ActiveRecord


def _input(**overrides: Any) -> MemoryRecordWriteInput:
    values: dict[str, Any] = {
        "org": "acme",
        "namespace": "notes",
        "schema_name": "contact",
        "memory_key": "k",
        "fields": {"name": {"value": "Ada"}},
        **overrides,
    }
    return MemoryRecordWriteInput(**values)


@pytest.mark.parametrize("version", ["absent", "0", "1735000000000000000"])
def test_the_model_takes_absent_and_a_decimal_version(version: str) -> None:
    assert _input(if_record_version=version).if_record_version == version


@pytest.mark.parametrize("version", ["", "Absent", "-1", "1.5", "0x10", "1" * 21])
def test_the_model_refuses_any_other_version(version: str) -> None:
    with pytest.raises(ModelError):
        _input(if_record_version=version)


def test_no_version_writes_unconditionally() -> None:
    records._check_record_version(_input(), None)
    records._check_record_version(_input(), records._Served(7))


def _active(namespace: str, version: int, set_id: int = 0) -> ActiveRecord:
    return ActiveRecord(
        "11111111-1111-1111-1111-111111111111",
        None,
        "{}",
        None,  # type: ignore[arg-type]
        namespace=namespace,
        version=version,
        label_set_id=set_id,
    )


def _refusal(served: Any, sent: str) -> dict[str, Any]:
    with pytest.raises(PreconditionFailedError) as refused:
        records._check_record_version(_input(if_record_version=sent), served)
    return {"message": refused.value.message, **refused.value.extra}


def test_a_hidden_only_key_answers_as_an_absent_one() -> None:
    from server.core.label_scope import LabelScope

    hidden = _active("notes~derived", 9, set_id=5)
    pair = rules.pair_of([hidden], LabelScope(targets=("notes",)))
    assert pair.served is None
    assert _refusal(pair.served, "9") == _refusal(None, "9")
    assert _refusal(None, "9")["current_version"] == ""
    records._check_record_version(_input(if_record_version="absent"), pair.served)


def test_a_stale_version_names_the_served_one() -> None:
    body = _refusal(_active("notes", 12), "9")
    assert body["current_version"] == "12"
    assert "current_version='12'" in body["message"]
    records._check_record_version(_input(if_record_version="12"), _active("notes", 12))
