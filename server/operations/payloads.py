"""Opaque caller content in operation outputs, unchanged by response shaping."""

from __future__ import annotations

import types
from dataclasses import dataclass
from typing import Annotated, Any, TypeVar, Union, get_args, get_origin

from pydantic import BaseModel

_T = TypeVar("_T")
_PAYLOAD = "loom.verbatim_payload"
Payload = Annotated[_T, _PAYLOAD]


@dataclass(frozen=True)
class ProjectedRow:
    """Shape selected model fields without validating a complete model."""

    model: type[BaseModel]


def response_type(annotation: Any, data: Any) -> Any:
    """Resolve a union to the model or container represented by dumped data."""
    origin = get_origin(annotation)
    if origin is Annotated:
        base, *metadata = get_args(annotation)
        for marker in metadata:
            if isinstance(marker, ProjectedRow):
                return marker.model
        return response_type(base, data)
    if origin in (Union, types.UnionType):
        candidates = [response_type(a, data) for a in get_args(annotation) if a is not type(None)]
        models = [a for a in candidates if isinstance(a, type) and issubclass(a, BaseModel)]
        if models and isinstance(data, dict):
            return max(
                models,
                key=lambda m: sum(
                    (f.serialization_alias or f.alias or n) in data
                    for n, f in m.model_fields.items()
                ),
            )
        for candidate in candidates:
            if get_origin(candidate) is type(data):
                return candidate
        return Any
    return annotation


def response_field(annotation: Any, data: Any, key: str | int) -> tuple[Any, bool]:
    """The child's type and whether it is a declared opaque payload."""
    annotation = response_type(annotation, data)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        for name, field in annotation.model_fields.items():
            if key in (name, field.serialization_alias, field.alias):
                return field.annotation, _PAYLOAD in field.metadata
        return Any, False
    args = get_args(annotation)
    origin = get_origin(annotation)
    child = (
        args[1]
        if origin is dict and len(args) == 2
        else args[0]
        if origin is list and args
        else Any
    )
    if get_origin(child) is Annotated:
        metadata = get_args(child)
        return child, _PAYLOAD in metadata[1:]
    return child, False
