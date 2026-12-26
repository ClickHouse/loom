"""The answers the dashboard's journey specs stub for an op (`frontend/e2e/journeys/*.json`,
each `{"op": ..., "answer": ...}`) hold the shape that op's output model serves: a renamed
or retyped field fails here before a spec passes on an answer no server sends."""

from __future__ import annotations

import json
import types
import typing
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from server.operations.registry import OPERATIONS_BY_NAME

ROOT = Path(__file__).resolve().parents[2]
JOURNEYS = ROOT / "frontend/e2e/journeys"
FIXTURES = sorted(JOURNEYS.glob("*.json"))


def _models(annotation: Any) -> list[type[BaseModel]]:
    """The models an annotation holds directly, in a union or in a list."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType, list, tuple, typing.Annotated):
        return [m for arg in typing.get_args(annotation) for m in _models(arg)]
    return []


def _unknown_keys(model: type[BaseModel], value: Any, at: str) -> list[str]:
    """The keys of `value` that `model` names no field for, at any depth a model types."""
    if isinstance(value, list):
        return [k for i, item in enumerate(value) for k in _unknown_keys(model, item, f"{at}[{i}]")]
    if not isinstance(value, dict):
        return []
    names = {f.alias or n: n for n, f in model.model_fields.items()}
    found = [f"{at}.{key}" for key in value if key not in names]
    for key, item in value.items():
        field = model.model_fields.get(names.get(key, ""))
        for inner in _models(field.annotation) if field else []:
            found += _unknown_keys(inner, item, f"{at}.{key}")
    return found


def test_there_are_journey_fixtures() -> None:
    assert FIXTURES, f"no fixture under {JOURNEYS}"


@pytest.mark.parametrize("path", FIXTURES, ids=[p.name for p in FIXTURES])
def test_each_journey_answer_is_one_its_op_serves(path: Path) -> None:
    fixture = json.loads(path.read_text())
    assert set(fixture) == {"op", "answer"}, path.name
    op = OPERATIONS_BY_NAME.get(fixture["op"])
    assert op is not None, f"{path.name} names {fixture['op']!r}, which no operation is"
    op.output_model.model_validate(fixture["answer"])
    assert _unknown_keys(op.output_model, fixture["answer"], "answer") == [], path.name
