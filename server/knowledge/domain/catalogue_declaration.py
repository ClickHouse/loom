"""The declaration of an entity catalogue in a live source's spec
(docs/features/knowledge.md#entity-catalogues): the operation it runs and which of the
operation's columns hold each part of a record. The spec parsers of every engine, the wire
and the catalogue worker share these values. Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated, Any, Final

from pydantic import Field
from pydantic import ValidationError as ShapeError

from server.core.input_bounds import ClosedModel
from server.live.domain.model import OPERATION_PATTERN

# not a setting: the catalogues one spec declares
CATALOGUES_MAX: Final = 8

_COLUMN = r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$"
_ATTR = r"^[a-z][a-z0-9_]{0,63}$"
Column = Annotated[str, Field(pattern=_COLUMN)]
AttributeName = Annotated[str, Field(pattern=_ATTR)]


class CatalogueColumns(ClosedModel):
    """Which column of the operation's answer holds each part of a record."""

    # The record key; each value must match the kind's key pattern in full.
    key: Column
    names: list[Column] = Field(default_factory=list, max_length=8)
    # Columns holding other keys of the same kind.
    aliases: list[Column] = Field(default_factory=list, max_length=8)
    # The kind's match key -> the column holding its value.
    match_keys: dict[AttributeName, Column] = Field(default_factory=dict, max_length=8)
    # An identity attribute of the kind -> the column holding its value.
    attributes: dict[AttributeName, Column] = Field(default_factory=dict, max_length=32)


class CatalogueDeclaration(ClosedModel):
    """One catalogue of a spec: the operation it runs, with no parameters, and the kind
    whose records it refreshes from the declared columns."""

    operation: str = Field(pattern=OPERATION_PATTERN)
    entity_kind: AttributeName
    columns: CatalogueColumns
    # The column that splits the catalogue into partitions; None: one partition ''.
    partition_column: Column | None = None
    # The identity attributes the catalogue stores, the keys of `columns.attributes`.
    identity_attributes: list[AttributeName] = Field(default_factory=list, max_length=32)


def readable(stored: Iterable[Any]) -> tuple[list[CatalogueDeclaration], bool]:
    """The declarations of a stored spec this build can read, and whether that is all of
    them: one a later build wrote with a field this build lacks is left out."""
    out: list[CatalogueDeclaration] = []
    whole = True
    for raw in stored:
        try:
            out.append(CatalogueDeclaration.model_validate(raw))
        except ShapeError:
            whole = False
    return out, whole
