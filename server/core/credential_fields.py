"""The input fields that carry a credential, and a call's arguments without them.

A field marked `server.operations.base.CREDENTIAL` holds a password, a token or a secret.
An unkeyed digest of a body that holds one lets whoever reads the digest test guesses of a
weak credential against it. So what is stored about a call is built from its arguments
without those fields (`without_credentials`: the ledger's `args`), or hashed under a key
only the deployment holds (`server.core.idempotency.request_hash`).

`alias_keys` reads the keys of any field's alias: the census of an input's argument names
(`server.operations.arguments.known_fields`) reads a field's keys through it as this
module does.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from functools import cache
from typing import Any, get_args, get_origin

from pydantic import AliasChoices, AliasPath, BaseModel, RootModel

# The schema key `server.operations.base.CREDENTIAL` sets on a field.
_MARK = "x-loom-credential"


def _held(
    annotation: Any, maps: int = 0, roots: frozenset[type] = frozenset()
) -> Iterator[tuple[int, type[BaseModel]]]:
    """Each model `annotation` holds: itself, or inside a list, tuple, set, Optional or
    union at any depth, with how many mappings it is a value of on the way. A root model
    is sent as its root, so it is read as what its root holds, once: `roots` are the root
    models being read, one of which can hold itself."""
    if isinstance(annotation, type) and issubclass(annotation, RootModel):
        if annotation not in roots:
            root = annotation.model_fields["root"].annotation
            yield from _held(root, maps, roots | {annotation})
        return
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield maps, annotation
        return
    origin, inside = get_origin(annotation), get_args(annotation)
    if isinstance(origin, type) and issubclass(origin, Mapping):
        maps, inside = maps + 1, inside[1:]
    for one in inside:
        yield from _held(one, maps, roots)


def alias_keys(alias: Any) -> Iterator[str]:
    """The top-level keys a field's alias reads: itself, each choice of several, or the
    first step of a path."""
    if isinstance(alias, str):
        yield alias
    elif isinstance(alias, AliasChoices):
        for choice in alias.choices:
            yield from alias_keys(choice)
    elif isinstance(alias, AliasPath) and alias.path and isinstance(alias.path[0], str):
        yield alias.path[0]


@cache  # by the model class: its fields are fixed once it is defined
def _fields(
    model: type[BaseModel],
) -> tuple[frozenset[str], frozenset[str], tuple[tuple[str, int, type[BaseModel]], ...]]:
    """Of `model`: the keys of its fields marked as carrying a credential, the keys of its
    other fields, and each model another field holds, as (key, mappings on the way,
    model). A field is read under its name and under each key an alias of it reads."""
    marked: set[str] = set()
    others: set[str] = set()
    held: list[tuple[str, int, type[BaseModel]]] = []
    for name, info in model.model_fields.items():
        keys = {name, *alias_keys(info.alias), *alias_keys(info.validation_alias)}
        extra = info.json_schema_extra
        if isinstance(extra, dict) and extra.get(_MARK) is True:
            marked |= keys
            continue
        others |= keys
        held += [(key, maps, sub) for maps, sub in _held(info.annotation) for key in keys]
    return frozenset(marked), frozenset(others - marked), tuple(held)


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
        marked, _, held = _fields(one)
        if marked:
            return True
        todo += [sub for _, _, sub in held]
    return False


def without_credentials(model: Any, value: Any, *, keep: frozenset[str] = frozenset()) -> Any:
    """`value`, what a call sent for `model`, without the fields marked as carrying a
    credential, at any depth, and without the keys that `model` and each model walked on
    the way to such a field do not declare: a credential sent under another name than the
    field's is left out too. `keep` names keys of `value` itself that stay though `model`
    declares none of them. A value that is no object where one is read is left out, None
    in its place: a call the model refuses can send the credential itself there. Any
    value is returned as it is when `model` carries no credential."""
    return _without(model, value, 0, keep)


def _without(model: Any, value: Any, maps: int, keep: frozenset[str] = frozenset()) -> Any:
    """`without_credentials` of a `value` that holds what `model` reads inside `maps`
    mappings, read value by value; a list or tuple is read item by item."""
    if not carries_credential(model):
        return value
    if isinstance(value, list | tuple):
        return [_without(model, item, maps) for item in value]
    if not isinstance(value, dict):
        return None
    if maps:
        return {key: _without(model, item, maps - 1) for key, item in value.items()}
    marked, others, held = _fields(model)
    kept = {
        key: item
        for key, item in value.items()
        if key not in marked and (key in others or key in keep)
    }
    for key, below, sub in held:
        if key in kept:
            kept[key] = _without(sub, kept[key], below)
    return kept


__all__ = ["alias_keys", "carries_credential", "without_credentials"]
