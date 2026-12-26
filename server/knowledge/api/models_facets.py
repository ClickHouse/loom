"""Wire models of facet filters and counts: the `facets` conditions `knowledge.search`
and `search.query` take, the `facet_counts` they answer, and the declared fields
`knowledge.source.list` names."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field, StrictBool, StrictFloat, StrictInt, model_validator

from server.core.input_bounds import ClosedModel
from server.knowledge.domain.facets import FIELD_PATTERN, VALUE_CHARS_MAX
from server.settings.catalog import FACET_COUNT_FIELDS_CEILING

FACET_FILTER_FIELDS_MAX = 16  # not a setting: the wire contract's bound on `facets`
FACET_SET_VALUES_MAX = 100  # not a setting: the values one set condition may list
# The most fields one `facet_counts` may name: knowledge_facet_count_max_fields's ceiling.
FACET_COUNT_FIELDS_WIRE = FACET_COUNT_FIELDS_CEILING

FacetField = Annotated[str, Field(pattern=FIELD_PATTERN)]
# Strict, so a text value is never read as another type and `true` never as 1.
FacetScalar = (
    Annotated[str, Field(min_length=1, max_length=VALUE_CHARS_MAX, strict=True)]
    | StrictInt
    | StrictFloat
    | StrictBool
)


class FacetRange(ClosedModel):
    # Inclusive bounds, read as the facet's type: a number, seconds for a duration, ISO
    # 8601 for a datetime, dotted digits for a version. At least one.
    gte: FacetScalar | None = None
    lte: FacetScalar | None = None

    @model_validator(mode="after")
    def _one_bound(self) -> FacetRange:
        if self.gte is None and self.lte is None:
            raise ValueError("a range names gte, lte or both")
        return self


FacetSet = Annotated[
    list[FacetScalar], Field(min_length=1, max_length=FACET_SET_VALUES_MAX, fail_fast=True)
]
# A value, a list of values (any one matches) or a range.
FacetCondition = FacetScalar | FacetSet | FacetRange
FacetFilters = Annotated[
    dict[FacetField, FacetCondition],
    Field(max_length=FACET_FILTER_FIELDS_MAX, fail_fast=True),
]

FACETS_DESCRIPTION = (
    "Only items whose facet matches: a value, a list of values (any), or {gte, lte}; every "
    "field must match. Unset: no facet filter."
)
FACET_COUNTS_DESCRIPTION = (
    "Facet fields to count over every readable item that passes the filters, not only the "
    "returned page."
)
FACET_VALUES_DESCRIPTION = (
    "Values listed per counted field; default and ceiling knowledge_facet_count_max_values."
)


class FacetValueCount(BaseModel):
    value: str
    count: int = Field(ge=0)


class FacetFieldCounts(BaseModel):
    # The most frequent values first, ties by value.
    values: list[FacetValueCount]
    # Value counts not listed: an item with two unlisted values adds two.
    other_count: int = Field(ge=0)
    # How many values the field has over the count set.
    distinct_values: int = Field(ge=0)
    # Items of the count set with no value for the field.
    missing: int = Field(ge=0)


class FacetFieldDeclared(BaseModel):
    field: str
    # The value types the sources declare it as, sorted; two or more is a type conflict,
    # which a range over the field refuses.
    types: list[str]
    # Its class is one your access to the namespace does not include
    # (docs/architecture/sharing.md#field-classes): its values count as `masked`, and a
    # filter that compares its values is refused (403 `field_class_not_granted`).
    masked: bool = False
