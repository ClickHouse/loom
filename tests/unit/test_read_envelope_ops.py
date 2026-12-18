"""Every read op's answer against the shared reply envelope: a field with an envelope
name has the envelope's type, and no field repeats an envelope meaning under another
name. A field that predates the envelope is listed with the reason it stays, and an
entry that no longer matches a field fails, so the list cannot go stale."""

from __future__ import annotations

import types
import typing
from collections.abc import Iterator
from typing import Any

from pydantic import BaseModel

from server.core import past_time, read_envelope
from server.core.read_envelope import Applied, Coverage, Cut, Envelope, NextCall
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME

# The read ops whose answers carry the envelope.
ENVELOPE_OPS = (
    "search.query",
    "knowledge.search",
    "knowledge.get",
    "knowledge.list",
    "insights.query",
    "memory.search",
    "memory.for_file",
    "context.pack",
    "conversation.search",
    "skill.list",
)
# The envelope's fields, checked on the top level of an answer.
ENVELOPE_TYPES: dict[str, Any] = {
    "coverage": Coverage,
    "applied": list[Applied],
    "truncated": bool,
    "cut": Cut,
    "ignored_args": list[str],
    "namespaces_unread_count": int,
    "set_changed": bool,
}
# A hit's own continuation, checked one level into each list of models.
HIT_TYPES: dict[str, Any] = {"next": NextCall}
# Names that repeat an envelope meaning on the top level of an answer. A top-level
# `next` would repeat `cut.next`, the reply's one continuation.
DUPLICATE_NAMES = frozenset(
    {
        "namespaces_skipped",
        "withheld",
        "next_page",
        "next_cursor",
        "vector_index_skipped",
        "history_coverage",
        "partial",
        "partial_reason",
        "next",
    }
)
# Fields that predate the envelope, each with why it stays: the op's maturity first.
LEGACY: dict[tuple[str, str], str] = {
    ("knowledge.search", "vector_index_skipped"): (
        "stable; repeats the skipped entries of the leg's vector index methods"
    ),
    ("knowledge.search", "next_cursor"): (
        "stable; the date-order cursor, which a cut's `cut.next.arguments.cursor` repeats"
    ),
    ("knowledge.search", "namespaces_skipped"): (
        "stable; names what a `fanout_limit` leg's `namespaces` names"
    ),
    ("knowledge.list", "next_cursor"): (
        "stable; the list cursor, which a cut's `cut.next.arguments.cursor` repeats"
    ),
    ("knowledge.get", "coverage"): (
        "stable; holds the extraction report until the op's contract moves it to its own field"
    ),
    ("knowledge.get", "history_coverage"): (
        "stable; the past-time block, named apart while `coverage` holds the extraction report"
    ),
    ("memory.search", "namespaces_skipped"): (
        "stable; names what a `fanout_limit` or `scope_ceiling` leg's `namespaces` names"
    ),
    ("memory.search", "next_page"): (
        "stable; the page handle, which only the `search.query` rendering moves to `cut.next`"
    ),
    ("memory.search", "next"): "stable; a continuation hint in words",
    ("memory.search", "results[].next"): "stable; a continuation hint in words on each hit",
    ("memory.search", "taken_up_results[].next"): (
        "stable; a continuation hint in words on each hit"
    ),
    ("memory.for_file", "namespaces_skipped"): (
        "stable; names what a `fanout_limit` leg's `namespaces` names"
    ),
    ("context.pack", "partial"): (
        "stable; the sections a deadline cut, which legs `cut_off` with reason `deadline` name"
    ),
    ("context.pack", "partial_reason"): "stable; why `partial` is set",
    ("search.query", "withheld"): "experimental; moves into `coverage.withheld`",
    ("search.query", "namespaces_skipped"): (
        "experimental; moves into the `namespaces` of a `fanout_limit` leg"
    ),
    ("conversation.search", "namespaces_skipped"): (
        "experimental; moves into the `namespaces` of a `fanout_limit` leg"
    ),
    ("skill.list", "namespaces_skipped"): (
        "experimental; moves into the `namespaces` of a `fanout_limit` leg"
    ),
    ("skill.list", "next_cursor"): "experimental; cursor paging until the list adopts `cut.next`",
}


def _bare(annotation: Any) -> Any:
    """`annotation` without an optional `None`."""
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        rest = [a for a in typing.get_args(annotation) if a is not type(None)]
        if len(rest) == 1:
            return rest[0]
    return annotation


def _hit_models(annotation: Any) -> list[type[BaseModel]]:
    """The models a list field holds: an answer's hits."""
    bare = _bare(annotation)
    if typing.get_origin(bare) is not list:
        return []
    item = _bare(typing.get_args(bare)[0])
    return [item] if isinstance(item, type) and issubclass(item, BaseModel) else []


def _findings(op: str) -> Iterator[tuple[str, str]]:
    """(path, what is wrong) for each field of `op`'s answer at odds with the envelope."""
    for name, info in OPERATIONS_BY_NAME[op].output_model.model_fields.items():
        if name in ENVELOPE_TYPES and _bare(info.annotation) != ENVELOPE_TYPES[name]:
            yield name, f"is {info.annotation}, not the envelope's {ENVELOPE_TYPES[name]}"
        elif name in DUPLICATE_NAMES:
            yield name, "repeats an envelope meaning"
        for model in _hit_models(info.annotation):
            for hit_field, hit_info in model.model_fields.items():
                wanted = HIT_TYPES.get(hit_field)
                if wanted is not None and _bare(hit_info.annotation) != wanted:
                    yield f"{name}[].{hit_field}", f"is {hit_info.annotation}, not {wanted}"


def test_every_envelope_op_is_registered() -> None:
    assert [op for op in ENVELOPE_OPS if op not in OPERATIONS_BY_NAME] == []


def test_the_types_are_the_envelope_fields() -> None:
    """The checked names and types are the envelope's own fields."""
    fields = {k: _bare(v.annotation) for k, v in Envelope.model_fields.items()}
    assert fields == ENVELOPE_TYPES


def test_every_read_op_answers_with_the_envelope() -> None:
    """Fails on a field that names an envelope field with another type, a hit
    continuation of another type, or a field that repeats an envelope meaning, unless
    `LEGACY` gives its reason; and on a `LEGACY` entry that matches nothing."""
    found = {(op, path): why for op in ENVELOPE_OPS for path, why in _findings(op)}
    unlisted = {key: why for key, why in found.items() if key not in LEGACY}
    assert unlisted == {}, "use the envelope type, or list the field in LEGACY with its reason"
    assert sorted(set(LEGACY) - set(found)) == [], "drop LEGACY entries that match no field"


def test_every_legacy_reason_starts_with_the_op_maturity() -> None:
    for (op, path), reason in LEGACY.items():
        maturity = OPERATIONS_BY_NAME[op].maturity
        assert reason.startswith(f"{maturity}; ") and len(reason) > len(maturity) + 2, (op, path)


def _coverage_types(annotation: Any, seen: set[type]) -> Iterator[type]:
    """Every class named `Coverage` reachable from `annotation` through models."""
    for arg in typing.get_args(annotation):
        yield from _coverage_types(arg, seen)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation.__name__ == "Coverage":
            yield annotation
        if annotation in seen:
            return
        seen.add(annotation)
        for info in annotation.model_fields.values():
            yield from _coverage_types(info.annotation, seen)


def test_every_coverage_field_is_the_shared_model() -> None:
    """One coverage model serves every answer: fails when an output carries another
    class of that name, or when the past-time module defines one again."""
    seen: set[type] = set()
    found = {t for op in ALL_OPERATIONS for t in _coverage_types(op.output_model, seen)}
    assert found == {read_envelope.Coverage}
    assert not hasattr(past_time, "Coverage")
