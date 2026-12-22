"""The input fields that carry a credential, and a call's arguments without them.

A field marked `server.operations.base.CREDENTIAL` holds a password, a token or a secret.
An unkeyed digest of a body that holds one lets whoever reads the digest test guesses of a
weak credential against it. So what is stored about a call is built from its arguments
without those fields (`without_credentials`: the ledger's `args`), or hashed under a key
only the deployment holds (`server.core.idempotency.request_hash`).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from functools import cache
from typing import Any, get_args, get_origin

from pydantic import BaseModel

# The schema key `server.operations.base.CREDENTIAL` sets on a field.
_MARK = "x-loom-credential"


def _held(annotation: Any, maps: int = 0) -> Iterator[tuple[int, type[BaseModel]]]:
    """Each model `annotation` holds: itself, or inside a list, tuple, set, Optional or
    union at any depth, with how many mappings it is a value of on the way."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield maps, annotation
        return
    origin, inside = get_origin(annotation), get_args(annotation)
    if isinstance(origin, type) and issubclass(origin, Mapping):
        maps, inside = maps + 1, inside[1:]
    for one in inside:
        yield from _held(one, maps)


@cache  # by the model class: its fields are fixed once it is defined
def _fields(
    model: type[BaseModel],
) -> tuple[frozenset[str], tuple[tuple[str, int, type[BaseModel]], ...]]:
    """Of `model`: the keys of its fields marked as carrying a credential, and each model
    another field holds, as (key, mappings on the way, model). A field is read under its
    name and under its alias."""
    marked: set[str] = set()
    held: list[tuple[str, int, type[BaseModel]]] = []
    for name, info in model.model_fields.items():
        keys = {name, *(a for a in (info.alias, info.validation_alias) if isinstance(a, str))}
        extra = info.json_schema_extra
        if isinstance(extra, dict) and extra.get(_MARK) is True:
            marked |= keys
            continue
        held += [(key, maps, sub) for maps, sub in _held(info.annotation) for key in keys]
    return frozenset(marked), tuple(held)


@cache  # by the model class
def carries_credential(model: Any) -> bool:
    """Whether `model` is an input model with a field marked as carrying a credential, its
    own or one of a model it holds at any depth."""
    seen: set[Any] = set()
    todo = [model]
    while todo:
        one = todo.pop()
        if one in seen or not (isinstance(one, type) and issubclass(one, BaseModel)):
            continue
        seen.add(one)
        marked, held = _fields(one)
        if marked:
            return True
        todo += [sub for _, _, sub in held]
    return False


def without_credentials(model: Any, value: Any, maps: int = 0) -> Any:
    """`value`, what a call sent for `model`, without the fields marked as carrying a
    credential, at any depth. A list or tuple is read item by item and `maps` mappings
    value by value; a value of another shape than the model's is returned as it is, and
    so is any value when `model` carries no credential."""
    if not carries_credential(model):
        return value
    if isinstance(value, list | tuple):
        return [without_credentials(model, item, maps) for item in value]
    if not isinstance(value, dict):
        return value
    if maps:
        return {key: without_credentials(model, item, maps - 1) for key, item in value.items()}
    marked, held = _fields(model)
    kept = {key: item for key, item in value.items() if key not in marked}
    for key, below, sub in held:
        if key in kept:
            kept[key] = without_credentials(sub, kept[key], below)
    return kept


__all__ = ["carries_credential", "without_credentials"]
