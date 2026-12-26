"""Wire models of `knowledge.query`: a typed plan over published datasets, and
its typed result with the receipt that names the snapshots it read."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StrictBool, StrictFloat, StrictInt, model_validator

from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput, SparseEnvelope
from server.knowledge.api.models_facets import FacetField
from server.knowledge.domain.extract.artifact import MAX_COLUMN_CHARS
from server.operations.arguments import PerItemInput
from server.operations.reply_shape import ReplyResume

# One filter value's text, and one list's bytes: each is one parameter of the
# statement, which ClickHouse takes up to 128 KiB of. A list of text values is
# counted as the client sends it; a number or boolean in it is counted by its
# Python text, within a few bytes of the text sent (`1.23456789012346e+15` for
# 1234567890123456.0), and any other list's values send at most about 42 bytes
# each (a decimal's 38 digits): 1,000 of either stay far under the cap.
MAX_VALUE_CHARS = 1024  # not a setting: the wire contract's bound
MAX_LIST_BYTES = 100_000  # not a setting: held under ClickHouse's 128 KiB parameter cap

# A value a filter compares with: read as the column's type (a date as ISO text).
# Strict, so a text value is never read as another type (a long run of digits as
# the integer they spell).
Scalar = (
    Annotated[str, Field(max_length=MAX_VALUE_CHARS, strict=True)]
    | StrictInt
    | StrictFloat
    | StrictBool
)


# What the client escapes with a backslash in a parameter (clickhouse-connect's
# `binding.must_escape`).
_ESCAPED = ("\\", "'", "`", "\t", "\n")


def sent_bytes(v: Any) -> int:
    """`v`'s bytes in a text list parameter: its UTF-8, a backslash before each
    character the client escapes, its two quotes and the `, ` after it."""
    text = str(v)
    return len(text.encode()) + sum(text.count(c) for c in _ESCAPED) + 4


# Bounds of one plan: what one request may ask.
MAX_DATASETS = 4  # not a setting: the wire contract's bound
MAX_FILTERS = 32  # not a setting: the wire contract's bound
MAX_GROUPS = 8  # not a setting: the wire contract's bound
MAX_AGGREGATES = 16  # not a setting: the wire contract's bound
MAX_SELECTED = 32  # not a setting: the wire contract's bound
MAX_FILTER_VALUES = 1000  # not a setting: the wire contract's bound
MAX_ROWS = 1000  # not a setting: the wire contract's bound
MAX_ORDER = 4  # not a setting: the wire contract's bound
FACET_DATASET_SOURCES_MAX = 32  # not a setting: the wire contract's bound

_NAME = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"

FilterOp = Literal[
    "eq",
    "ne",
    "lt",
    "le",
    "gt",
    "ge",
    "in",
    "not_in",
    "is_null",
    "not_null",
    "contains",
    "starts_with",
]
AggregateFn = Literal["count", "count_distinct", "sum", "avg", "min", "max", "p50", "p95"]


class QueryDataset(BaseModel):
    # The name column references use for this dataset (default d); each dataset needs its own.
    alias: str = Field(default="d", pattern=r"^[a-z][a-z0-9_]{0,31}$")
    # `dataset`: an ingested source's table, named by `source_uri` and `dataset_id`.
    # `facets`: the namespace's live readable items, one row per item and a column per
    # named facet field, read alone with group_by and aggregates.
    kind: Literal["dataset", "facets"] = "dataset"
    # The ingested source the dataset belongs to; a `dataset` names it.
    source_uri: str | None = Field(default=None, min_length=1)
    # The dataset, as knowledge.dataset_get names it; its live snapshot is read. A
    # `dataset` names it.
    dataset_id: str | None = Field(default=None, min_length=1)
    # A `facets` dataset only: the sources and kinds whose items are rows; unset reads
    # every source.
    sources: list[Annotated[str, Field(min_length=1, max_length=256)]] | None = Field(
        default=None, max_length=FACET_DATASET_SOURCES_MAX, fail_fast=True
    )
    kinds: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = Field(
        default=None, max_length=FACET_DATASET_SOURCES_MAX, fail_fast=True
    )
    # A `facets` dataset only: the facet fields the plan names as columns.
    fields: list[FacetField] | None = Field(
        default=None, min_length=1, max_length=MAX_SELECTED, fail_fast=True
    )

    @model_validator(mode="after")
    def _kind_fields(self) -> QueryDataset:
        if self.kind == "dataset" and (not self.source_uri or not self.dataset_id):
            raise ValueError("a dataset names source_uri and dataset_id")
        if self.kind == "dataset" and (self.sources or self.kinds or self.fields):
            raise ValueError("sources, kinds and fields apply to a facets dataset")
        if self.kind == "facets" and (self.source_uri or self.dataset_id):
            raise ValueError("a facets dataset takes sources, kinds and fields, not source_uri")
        if self.kind == "facets" and not self.fields:
            raise ValueError("a facets dataset names its fields")
        return self


class QueryColumn(BaseModel):
    # The alias of the dataset that holds the column; empty when the plan has one dataset.
    dataset: str = ""
    # The column's name, as knowledge.dataset_get lists it.
    column: str = Field(min_length=1, max_length=MAX_COLUMN_CHARS)


class QueryFilter(BaseModel):
    # The column compared; every filter must hold for a row to count (AND).
    column: QueryColumn
    # The comparison: contains and starts_with (case-sensitive) apply to text; lt, le, gt
    # and ge to ordered types; a null meets none but is_null (ne and not_in skip it too).
    op: FilterOp
    # The value compared with, read as the column's type: a date or date-time as ISO text (an
    # offset read as UTC), a duration as seconds or H:MM:SS, a number to at most nine decimal
    # places where its column is a decimal (more is refused); in, not_in and the null tests
    # take none.
    value: Scalar | None = None
    # The values of in and not_in: at most 1,000, of about 100 KB in all as UTF-8.
    values: list[Scalar] = Field(default_factory=list, max_length=MAX_FILTER_VALUES, fail_fast=True)

    @model_validator(mode="after")
    def _values_fit_a_parameter(self) -> QueryFilter:
        lists, takes_none = self.op in ("in", "not_in"), self.op in ("is_null", "not_null")
        if (self.value is not None or self.values) and takes_none:
            raise ValueError(f"{self.op} takes no value")
        if self.value is not None and lists:
            raise ValueError(f"{self.op} takes no value; its list is values")
        if self.values and not lists:
            raise ValueError(f"{self.op} takes one value, not values")
        if sum(sent_bytes(v) for v in self.values) > MAX_LIST_BYTES:
            raise ValueError(f"in and not_in values may be {MAX_LIST_BYTES} bytes in all")
        return self


class QueryJoin(BaseModel):
    # A column of a dataset already in the plan.
    left: QueryColumn
    # The column of the dataset joined, equal to `left` on every joined row (an inner join).
    right: QueryColumn


class QueryGroup(BaseModel):
    # The column the rows are grouped by.
    column: QueryColumn
    # For a date or date-time column, the period it is grouped by (UTC); empty for its value.
    bucket: Literal["", "day", "month", "year"] = ""
    # The result column's name; empty for the column's own.
    name: str = Field(default="", pattern=r"^$|" + _NAME)


class QueryAggregate(BaseModel):
    # The calculation: count (rows, or a column's values), count_distinct, sum, avg, min or
    # max; p50 and p95 (the median and 95th percentile) on a facets dataset alone.
    fn: AggregateFn
    # The column calculated over; omitted for count, which then counts rows.
    column: QueryColumn | None = None
    # The result column's name.
    name: str = Field(pattern=_NAME)


class QueryOrder(BaseModel):
    # A result column's name: a group's or an aggregate's, or a selected column's
    # (`<alias>.<column>` when the plan reads several datasets).
    by: str = Field(min_length=1)
    # True for the largest first.
    desc: bool = False


class KnowledgeQueryInput(ReplyResume, PerItemInput, AudienceInput):
    """Calculate over the live snapshots of ingested datasets with a typed
    plan: filters, inner joins, groups and aggregates, or the rows themselves.
    Every row of the datasets is read, never a sample, and the receipt names
    the snapshots. A facets dataset ({kind: "facets", fields}) reads one row per
    live readable item, with group_by over facet values, count and count_distinct
    over any field, sum over number and duration, and avg, min, max, p50 or p95
    over number, duration and datetime facets."""

    org: str
    namespace: str
    # The datasets the plan reads, each under its alias.
    datasets: list[QueryDataset] = Field(
        min_length=1,
        max_length=MAX_DATASETS,
        examples=[
            [{"source_uri": "reports/orders.csv", "dataset_id": "orders"}],
            [
                {
                    "alias": "f",
                    "kind": "facets",
                    "sources": ["tickets"],
                    "kinds": ["issue"],
                    "fields": ["severity"],
                }
            ],
        ],
    )
    # The conditions every row read must meet, applied in each dataset before any join.
    where: list[QueryFilter] = Field(
        default_factory=list,
        max_length=MAX_FILTERS,
        examples=[
            [
                {"column": {"column": "status"}, "op": "eq", "value": "open"},
                {"column": {"column": "severity"}, "op": "in", "values": ["high", "critical"]},
            ]
        ],
    )
    # How the datasets past the first join one already in the plan: one join each.
    joins: list[QueryJoin] = Field(default_factory=list, max_length=MAX_DATASETS - 1)
    # The columns the aggregates are calculated per; empty for one result row.
    group_by: list[QueryGroup] = Field(default_factory=list, max_length=MAX_GROUPS)
    # The calculations; empty to return the rows themselves (`select`).
    aggregates: list[QueryAggregate] = Field(default_factory=list, max_length=MAX_AGGREGATES)
    # The columns of each row returned when the plan has no aggregates; each is named
    # `<alias>.<column>` in the result when the plan reads several datasets.
    select: list[QueryColumn] = Field(default_factory=list, max_length=MAX_SELECTED)
    # The result's order, by result column names; groups, or rows in source order, by default.
    order_by: list[QueryOrder] = Field(default_factory=list, max_length=MAX_ORDER)
    # The result rows returned at most; `truncated` says when more matched.
    limit: int = Field(default=100, ge=1, le=MAX_ROWS)

    @model_validator(mode="after")
    def _aliases_are_distinct(self) -> KnowledgeQueryInput:
        aliases = [d.alias for d in self.datasets]
        if len(set(aliases)) != len(aliases):
            raise ValueError("each dataset needs an alias of its own")
        return self


class QueryResultColumn(BaseModel):
    # The column's name: a selected column's, a group's or an aggregate's.
    name: str
    # Its type: string, number, bool, date, datetime, time or duration (seconds).
    type: str


class QuerySnapshot(BaseModel):
    # The dataset's alias in the plan.
    alias: str
    # The source it was published from.
    source_uri: str
    # The dataset read.
    dataset_id: str
    # The source revision the snapshot was published from.
    revision: int
    # The snapshot read: the rows the result was calculated over.
    snapshot_id: str
    # The rows the snapshot holds.
    row_count: int
    # The source's rows not in the snapshot, since a value did not fit its column's type.
    rejected_rows: int
    # False when the extraction left part of the table out.
    complete: bool
    # inferred or approved: who decided the columns' types.
    schema_state: str


class QueryReceipt(BaseModel):
    # The snapshots read, one per dataset of the plan; empty for a facets dataset.
    snapshots: list[QuerySnapshot]
    # The plan as validated, without org and namespace.
    plan: Annotated[dict[str, Any], CONTENT]
    # The read-only statement the plan compiled to; every value in it is a parameter.
    sql: Annotated[str, CONTENT]
    # The statement's parameters, as text.
    params: Annotated[dict[str, str], CONTENT]
    # A facets dataset: the share of the items read holding each named field, 0 to 1.
    coverage: dict[str, float] | None = None
    # A facets dataset: the live readable items read, the rows before any group.
    items: int | None = None


class KnowledgeQueryOutput(SparseEnvelope, AudienceEcho):
    # The result's columns, in order.
    columns: list[QueryResultColumn]
    # The result's rows; a decimal or an integer JSON cannot hold exactly is its text, and
    # a facets dataset groups a field whose class your access does not include as
    # `masked`, with null for every aggregate of it but `count`.
    rows: list[list[Any]]
    # With no aggregates, each returned row's row id in each dataset, in the plan's dataset order.
    row_ids: list[list[int]] = Field(default_factory=list)
    # True when more rows matched than `limit` returned.
    truncated: bool = False
    # False when a dataset read is incomplete or rejected rows, or a facets dataset's count
    # set left readable items out: the result may not cover the source.
    complete: bool
    # Why the result is not complete, one reason per dataset.
    incomplete: list[str] = Field(default_factory=list)
    # What was read and how.
    receipt: QueryReceipt
