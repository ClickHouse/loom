"""The answers the dashboard's journey specs stub for an op (`frontend/e2e/journeys/*.json`,
each `{"op": ..., "answer": ...}`) hold the shape that op's output model serves: a renamed
or retyped field fails here before a spec passes on an answer no server sends."""

from __future__ import annotations

import functools
import json
import types
import typing
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from server.knowledge.api.models_sources import KnowledgeSourceEntry
from server.operations.registry import OPERATIONS_BY_NAME

ROOT = Path(__file__).resolve().parents[2]
JOURNEYS = ROOT / "frontend/e2e/journeys"
FIXTURES = sorted(JOURNEYS.glob("*.json"))


@functools.cache
def _adapter(annotation: Any) -> TypeAdapter[Any]:
    """`annotation`'s adapter, built once."""
    return TypeAdapter(annotation)


def _takes(annotation: Any, value: Any) -> bool:
    """Whether `annotation` validates `value`."""
    try:
        adapter = _adapter(annotation)
    except TypeError:  # an unhashable annotation is not cached
        adapter = TypeAdapter(annotation)
    try:
        adapter.validate_python(value)
    except ValidationError:
        return False
    return True


def _unknown(annotation: Any, value: Any, at: str) -> list[str]:
    """The keys of `value`, at any depth, that the model fields reached through `annotation`
    do not name; `value` is one `annotation` validates. Of a union's arms other than None,
    one alone holds `value` unchecked; of several, those that validate it are tried, and the
    one with the fewest unknown keys answers."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return _unknown_keys(annotation, value, at)
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is typing.Annotated:
        return _unknown(args[0], value, at)
    if origin in (typing.Union, types.UnionType):
        # A nested optional model is not validated again at each depth.
        arms = [arm for arm in args if arm is not type(None)]
        if len(arms) > 1:
            arms = [arm for arm in arms if _takes(arm, value)]
        return min((_unknown(arm, value, at) for arm in arms), key=len, default=[])
    if origin in (list, tuple, set, frozenset) and isinstance(value, list) and args:
        return [k for i, item in enumerate(value) for k in _unknown(args[0], item, f"{at}[{i}]")]
    if origin is dict and isinstance(value, dict) and len(args) == 2:
        return [k for key, item in value.items() for k in _unknown(args[1], item, f"{at}[{key!r}]")]
    return []


def _unknown_keys(model: type[BaseModel], value: Any, at: str) -> list[str]:
    """The keys of `value` that `model` names no field for, and those of each field's value."""
    if not isinstance(value, dict):
        return []
    names = {f.alias or n: n for n, f in model.model_fields.items()}
    found = [f"{at}.{key}" for key in value if key not in names]
    for key, item in value.items():
        field = model.model_fields.get(names.get(key, ""))
        if field is not None:
            found += _unknown(field.annotation, item, f"{at}.{key}")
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


def test_a_source_reads_alike_as_listed_and_inspected() -> None:
    """The setup steps (`frontend/e2e/sourceSetupSteps.ts`) keep each source as its
    knowledge.source.list row: a step gives the row a field of a journeys answer (a confirm's
    `channels`, an approval's `contract`), and knowledge.source.inspect answers the row laid
    over an inspect answer. So every field of a journeys list row is an inspect field, and
    every source field a knowledge.source answer holds takes its value both in a list row and
    in an inspect answer."""
    inspect = OPERATIONS_BY_NAME["knowledge.source.inspect"].output_model.model_fields
    shapes = {"a list row": KnowledgeSourceEntry.model_fields, "an inspect answer": inspect}
    wrong: list[str] = []
    for path in FIXTURES:
        fixture = json.loads(path.read_text())
        op, answer = fixture["op"], fixture["answer"]
        if not op.startswith("knowledge.source."):
            continue
        listed = op == "knowledge.source.list"
        for source in answer["sources"] if listed else [answer]:
            for key, value in source.items():
                at = f"{path.name}: {source.get('name')}.{key}"
                if listed and key not in inspect:
                    wrong.append(f"{at} is no inspect field")
                for shape, fields in shapes.items():
                    if key in fields and not _takes(fields[key].annotation, value):
                        wrong.append(f"{at} does not fit {shape}")
    assert wrong == []


class _Leaf(BaseModel):
    kept: int = 0


class _Other(BaseModel):
    other: int = 0


class _Holder(BaseModel):
    either: _Leaf | _Other | None = None
    by_name: dict[str, _Leaf] = {}
    rows: list[_Leaf] = []


@pytest.mark.parametrize(
    ("answer", "unknown"),
    [
        ({"either": {"kept": 1}}, []),
        ({"either": {"other": 1}}, []),
        ({"either": {"kept": 1, "stray": 2}}, ["answer.either.stray"]),
        ({"by_name": {"a": {"kept": 1}}}, []),
        ({"by_name": {"a": {"stray": 1}}}, ["answer.by_name['a'].stray"]),
        ({"rows": [{"kept": 1}, {"stray": 1}]}, ["answer.rows[1].stray"]),
    ],
)
def test_unknown_keys_take_a_union_arm_whole_and_read_mapped_values(
    answer: dict[str, Any], unknown: list[str]
) -> None:
    assert _unknown_keys(_Holder, answer, "answer") == unknown
