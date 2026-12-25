"""Every content op records the namespaces its reply serves from as its run's reads
(`server.memory.app.run_reads.record_reply`). An op is covered when its handler is
receipted (its receipts note each item's namespace), when the gate addresses it to one
namespace, when its answer's items carry their `namespace` (read from the answer), or when
`run_reads_census.json` names the file whose handler notes them (`note_served`) or says
why its answer holds no item of a namespace. A listed op that no longer exists fails. The
census also names the file whose document note records a served mirrored document as an
item read (`note_served_item`)."""

from __future__ import annotations

import importlib
import json
import typing
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from server.core import request_work
from server.core.label_scope import ItemRef
from server.operations.base import Operation
from server.operations.content import returns_content
from server.operations.registry import ALL_OPERATIONS

ROOT = Path(__file__).resolve().parents[2]
CENSUS = json.loads(Path(__file__).with_name("run_reads_census.json").read_text("utf-8"))


def _receipted(handler: Any) -> bool:
    seen: set[int] = set()
    while handler is not None and id(handler) not in seen:
        seen.add(id(handler))
        if getattr(handler, "__loom_receipted__", False):
            return True
        handler = getattr(handler, "__wrapped__", None)
    return False


def _one_namespace(op: Operation) -> bool:
    fields = op.input_model.model_fields
    return (
        not op.skip_namespace_authz
        and not op.row_scoped
        and "namespaces" not in fields
        and "namespace_scope" not in fields
    )


def _models(annotation: Any) -> list[type[BaseModel]]:
    out, stack = [], [annotation]
    while stack:
        a = stack.pop()
        if isinstance(a, type) and issubclass(a, BaseModel):
            out.append(a)
        else:
            stack.extend(typing.get_args(a))
    return out


def _items_carry_namespace(model: type[BaseModel], seen: set[type] | None = None) -> bool:
    seen = set() if seen is None else seen
    if model in seen:
        return False
    seen.add(model)
    return any(
        name == "namespace" or any(_items_carry_namespace(m, seen) for m in _models(f.annotation))
        for name, f in model.model_fields.items()
    )


def test_every_content_op_records_what_it_serves() -> None:
    uncovered = []
    for op in ALL_OPERATIONS:
        if not returns_content(op) or _receipted(op.handler) or _one_namespace(op):
            continue
        if _items_carry_namespace(op.output_model):
            continue
        if op.name in CENSUS["noted"]:
            source = (ROOT / CENSUS["noted"][op.name]).read_text("utf-8")
            if "request_work.note_served(" in source:
                continue
        if CENSUS["serves_no_namespace"].get(op.name, "").strip():
            continue
        uncovered.append(op.name)
    assert not uncovered, (
        "these content ops record no namespace they serve from; note each with "
        f"request_work.note_served and list it in run_reads_census.json: {sorted(uncovered)}"
    )


def test_every_listed_op_exists() -> None:
    names = {op.name for op in ALL_OPERATIONS}
    listed = set(CENSUS["noted"]) | set(CENSUS["serves_no_namespace"])
    assert not listed - names, f"listed ops that no longer exist: {sorted(listed - names)}"


def test_the_receipt_wrapper_marks_its_handlers() -> None:
    receipted = [op.name for op in ALL_OPERATIONS if _receipted(op.handler)]
    assert "memory.search" in receipted and "memory.get" in receipted


def test_the_census_document_note_records_a_served_mirrored_document_as_an_item() -> None:
    """A document the receipted handlers note is an item read when its namespace is a
    mirror, and none in any other namespace."""
    module = importlib.import_module(CENSUS["item_note"].removesuffix(".py").replace("/", "."))
    mirror, uri = "acl-" + "ab" * 12, "https://docs.example.com/plan"
    with request_work.collect_served() as served:
        module.note_document(mirror, uri, revision=1)
        module.note_document("team", "https://docs.example.com/notes", revision=1)
    assert served.items == {ItemRef(mirror, uri)}
    assert served.namespaces == {mirror, "team"}
