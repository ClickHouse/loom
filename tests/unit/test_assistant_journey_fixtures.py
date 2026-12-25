"""Every journey fixture is an answer its op serves today.

A journey test enters a step whose surface another part of Loom owns as the answer that
step's op serves, kept as a file `{"op": ..., "answer": ...}` under
`tests/fixtures/journeys/` or `chat_app/tests/fixtures/journeys/`, at any depth. A file
may also hold the `request` the answer is to, which a scripted server checks a call
against. Each file's answer is validated with its op's output model, and a top-level key
the model does not name is refused, since the model ignores one; its request is
validated with the op's input model. A change to either model fails here, with the
file's path, before a journey test reads a shape the op no longer serves or sends one it
no longer takes.
"""

from __future__ import annotations

import json
from pathlib import Path

import pydantic
import pytest

from server.operations.read_projection import wire_names
from server.operations.registry import OPERATIONS_BY_NAME

ROOT = Path(__file__).resolve().parents[2]
# A directory that does not exist yet contributes no file.
DIRS = (
    ROOT / "tests" / "fixtures" / "journeys",
    ROOT / "chat_app" / "tests" / "fixtures" / "journeys",
)


_KEYS = {"op", "answer"}


def fixtures() -> list[Path]:
    return sorted(path for d in DIRS if d.is_dir() for path in d.rglob("*.json"))


def problems(path: Path) -> list[str]:
    """What is wrong with the fixture at `path`, each naming the path; empty when its
    answer is one its op serves, to a request the op takes when it holds one."""
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        return [f"{path}: not JSON ({e})"]
    if not isinstance(held, dict) or not _KEYS <= set(held) <= _KEYS | {"request"}:
        keys = sorted(held) if isinstance(held, dict) else type(held).__name__
        return [f"{path}: holds {keys}, not op and answer and at most a request"]
    op = OPERATIONS_BY_NAME.get(str(held["op"]))
    if op is None:
        return [f"{path}: names {held['op']!r}, which the registry does not serve"]
    out = []
    if "request" in held:
        try:
            op.input_model.model_validate(held["request"])
        except pydantic.ValidationError as e:
            out.append(f"{path}: not a request of {op.name}: {e}")
    model = op.output_model
    try:
        model.model_validate(held["answer"])
    except pydantic.ValidationError as e:
        out.append(f"{path}: not an answer of {op.name}: {e}")
    else:
        if unnamed := sorted(set(held["answer"]) - wire_names(model)):
            out.append(f"{path}: answers {unnamed}, which {op.name} does not serve")
    return out


def test_there_is_a_journey_fixture() -> None:
    assert fixtures(), "no journey fixture found: the directories moved?"


@pytest.mark.parametrize("path", fixtures(), ids=lambda p: p.parent.name + "/" + p.name)
def test_each_fixture_is_an_answer_its_op_serves(path: Path) -> None:
    assert problems(path) == []


@pytest.mark.parametrize(
    ("held", "says"),
    [
        ({"op": "search.nothing", "answer": {}}, "which the registry does not serve"),
        ({"op": "search.query", "answer": {}, "note": "x"}, "not op and answer"),
        ({"op": "search.query"}, "not op and answer"),
        ({"op": "search.query", "answer": {"memory": []}}, "not an answer of search.query"),
        (
            {
                "op": "identity.members_in",
                "answer": {"all_members": True, "unresolved": 0, "members": 2},
            },
            "answers ['members'], which identity.members_in does not serve",
        ),
        ({"op": "search.query", "request": {}, "answer": {}}, "not a request of search.query"),
        ([], "not op and answer"),
    ],
)
def test_a_fixture_out_of_shape_is_named_by_its_path(
    tmp_path: Path, held: object, says: str
) -> None:
    path = tmp_path / "step.json"
    path.write_text(json.dumps(held), encoding="utf-8")
    (problem,) = problems(path)
    assert problem.startswith(f"{path}: ") and says in problem
