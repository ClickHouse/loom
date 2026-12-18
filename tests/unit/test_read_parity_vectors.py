"""Every read-only op of the surface census has a parity vector, and every vector is a
call its op accepts with the answer the op gives, or the refusal the op gives where the test
deployment cannot hold what the op reads (`tests/read_parity.py`)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from tests.read_parity import IDENTITY, ROOT, VECTORS_DIR, resolves

CENSUS = ROOT / "tests" / "unit" / "new_op_roles.json"
VECTORS = {
    path.stem: json.loads(path.read_text(encoding="utf-8")) for path in VECTORS_DIR.glob("*.json")
}
ANSWERED = {"op", "request", "answer", "volatile"}
REFUSED = {"op", "request", "refusal"}


def _names(model: Any) -> set[str]:
    """The keys a model's JSON holds: each field's alias, else its name."""
    return {f.serialization_alias or f.alias or name for name, f in model.model_fields.items()}


def test_every_read_only_census_op_has_a_vector() -> None:
    census = json.loads(CENSUS.read_text(encoding="utf-8"))
    read_only = {
        row["op"]
        for row in census
        if (op := OPERATIONS_BY_NAME.get(row["op"])) is not None and op.read_only
    }
    assert sorted(read_only - VECTORS.keys()) == []


@pytest.mark.parametrize("stem", sorted(VECTORS))
def test_the_vector_is_a_call_its_op_answers(stem: str) -> None:
    vector = VECTORS[stem]
    assert vector.keys() in (ANSWERED, REFUSED), sorted(vector)
    assert vector["op"] == stem
    op = OPERATIONS_BY_NAME.get(stem)
    assert op is not None and op.read_only, f"{stem} is not a registered read-only op"

    request = vector["request"]
    op.input_model.model_validate(request)
    assert sorted(request.keys() - _names(op.input_model)) == []
    declared = IDENTITY.keys() & _names(op.input_model)
    assert {k: request.get(k) for k in declared} == {k: IDENTITY[k] for k in declared}

    if "refusal" in vector:
        refusal = vector["refusal"]
        assert refusal.keys() == {"status", "code", "why"}
        assert 400 <= refusal["status"] < 600 and refusal["code"] and refusal["why"].strip()
        return
    answer = vector["answer"]
    op.output_model.model_validate(answer)
    assert sorted(answer.keys() - _names(op.output_model)) == []
    assert [p for p in vector["volatile"] if not resolves(answer, p)] == []
