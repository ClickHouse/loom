"""The `loom_chart` tool: an answer declares a chart over the rows of one of its own query
results, named by the result's digest (`receipts`), and the host checks the declaration
and builds a Vega-Lite v5 spec whose inline values are those rows, unchanged. It is a
host tool, no registry op, so no MCP listing shows it. A declaration the model can
correct is refused with its reason; one still refused when the answer ends is left out
with that reason, and the answer's text never changes
(docs/architecture/assistant.md#charts)."""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, NamedTuple, Self

from pydantic import Field, ValidationError, model_validator

from server.assistant.api.models import (
    CHART_COLUMN_MAX,
    CHART_RECEIPT_MAX,
    CHART_TITLE_MAX,
    LOWER_BOUND_NOTE,
    AssistantChart,
    ChartDropped,
    ChartMark,
    DropReason,
)
from server.assistant.domain import receipts
from server.assistant.domain.receipts import QUERY_OPS, REF_MIN, QueryReceipt
from server.core.hashing import canonical_json
from server.core.input_bounds import ClosedModel
from server.settings import settings

CHART_TOOL: Final = "loom_chart"
VEGA_LITE_V5: Final = "https://vega.github.io/schema/vega-lite/v5.json"
# A number written as text, as a query returns a decimal or a large integer.
NUMBER: Final = re.compile(r"[-+]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][-+]?[0-9]+)?")


class ChartDeclaration(ClosedModel):
    """What a `loom_chart` call declares: the receipt of the rows, the mark, the columns on
    x and y and the one that splits the rows into series, and the title. It takes no
    unknown key, and refuses many with one error (`ClosedModel`): text a tool returned can
    steer the arguments the model writes."""

    receipt: str = Field(min_length=REF_MIN, max_length=CHART_RECEIPT_MAX)
    mark: ChartMark
    x: str = Field(min_length=1, max_length=CHART_COLUMN_MAX)
    y: str = Field(min_length=1, max_length=CHART_COLUMN_MAX)
    color: str | None = Field(default=None, min_length=1, max_length=CHART_COLUMN_MAX)
    title: str = Field(min_length=1, max_length=CHART_TITLE_MAX)

    @model_validator(mode="after")
    def _arc_has_no_color(self) -> Self:
        # An arc's slices are x, and its colours follow them.
        if self.mark == "arc" and self.color is not None:
            raise ValueError("an arc takes no color")
        return self


@dataclass(frozen=True)
class ChartLimits:
    """The charts one answer may declare, the rows one chart may plot and the series it
    may draw."""

    per_answer: int
    max_points: int
    max_series: int

    @classmethod
    def current(cls) -> ChartLimits:
        """The limits as the settings hold them now: read once when an answer starts, so a
        change applies from the next answer."""
        return cls(
            settings.assistant_charts_per_answer,
            settings.assistant_chart_max_points,
            settings.assistant_chart_max_series,
        )


class DeclarationKey(NamedTuple):
    """What makes two declarations one chart: the bare digest of the receipt they name,
    the mark, the columns ('' for no color) and the title's key (`_title_key`)."""

    receipt: str
    mark: str
    x: str
    y: str
    color: str
    title: str


@dataclass
class Charting:
    """One answer's charts: the receipts it may chart, one per bare digest, the latest of
    them; its charts in declaration order, each by its declaration's key (`accepted`);
    and the declarations refused so far, the latest refusal of each title kept at the
    place of its first (`pending`)."""

    limits: ChartLimits
    receipts: dict[str, QueryReceipt] = field(default_factory=dict)
    charts: list[AssistantChart] = field(default_factory=list)
    accepted: dict[DeclarationKey, AssistantChart] = field(default_factory=dict)
    pending: dict[str, ChartDropped] = field(default_factory=dict)

    def add(self, found: Iterable[QueryReceipt]) -> None:
        # Two results with one digest: the later is the one the model read last.
        for receipt in found:
            self.receipts[receipts.bare(receipt.digest)] = receipt

    def refuse(self, drop: ChartDropped) -> None:
        """Keep `drop` as its title's latest refusal, unless a chart of that title is
        drawn: no title is both a chart and a drop."""
        title = _title_key(drop.title)
        if all(key.title != title for key in self.accepted):
            self.pending[title] = drop

    def draw(self, key: DeclarationKey, chart: AssistantChart) -> None:
        """Keep an accepted chart, which clears its title's refusal."""
        self.pending.pop(key.title, None)
        self.charts.append(chart)
        self.accepted[key] = chart

    def dropped(self) -> list[ChartDropped]:
        """The declarations still refused, in the order their titles were first declared."""
        return list(self.pending.values())


def offered(enabled: bool, limits: ChartLimits, ops: Iterable[str]) -> bool:
    """Whether an answer offers `loom_chart`: its `charts` option is on, it may declare a
    chart, and it is offered a query op whose rows a chart may plot."""
    return enabled and limits.per_answer > 0 and not QUERY_OPS.isdisjoint(ops)


# One constant, so the tool is sent byte for byte the same on every turn of every answer;
# it holds no limit, so a change of a setting never moves the provider's cached prefix.
_DESCRIPTOR: Final[dict[str, Any]] = {
    "type": "function",
    "function": {
        "name": CHART_TOOL,
        "description": (
            "Declare a chart over the rows of a query this answer ran. Name the query by the "
            "receipt its result carries, as written: sql_digest on an insights.query result, "
            "receipt.digest on a live.query call, loom_receipt on a knowledge.query result. "
            "The chart plots exactly those rows: x and y name result columns, y must hold "
            "numbers, and color may name a column that splits the rows into series (not for "
            "arc, whose slices are x). Aggregate in the query first: a chart never adds, drops "
            "or changes a row. Declare charts before writing the answer text."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["receipt", "mark", "x", "y", "title"],
            "properties": {
                "receipt": {
                    "type": "string",
                    "minLength": REF_MIN,
                    "maxLength": CHART_RECEIPT_MAX,
                },
                "mark": {"type": "string", "enum": ["bar", "line", "point", "arc"]},
                "x": {"type": "string", "minLength": 1, "maxLength": CHART_COLUMN_MAX},
                "y": {"type": "string", "minLength": 1, "maxLength": CHART_COLUMN_MAX},
                "color": {"type": "string", "minLength": 1, "maxLength": CHART_COLUMN_MAX},
                "title": {"type": "string", "minLength": 1, "maxLength": CHART_TITLE_MAX},
            },
        },
    },
}


def chart_descriptor() -> dict[str, Any]:
    """The `loom_chart` tool as an answer offers it, a copy of the one constant."""
    return copy.deepcopy(_DESCRIPTOR)


def annotate(op: str, result: dict[str, Any], found: Sequence[QueryReceipt]) -> dict[str, Any]:
    """The copy of a query result the model reads: a `knowledge.query` result with a
    receipt gains `loom_receipt`, the host's digest a chart names it by, since the op
    returns none. Every other result is shown as it is, its own digests being the
    receipts'."""
    if op != "knowledge.query" or not found:
        return result
    return {**result, "loom_receipt": found[0].digest}


def check(
    decl: ChartDeclaration, receipt: QueryReceipt | None, taken: int, limits: ChartLimits
) -> AssistantChart | ChartDropped:
    """The chart `decl` declares over `receipt`, the one its reference names
    (`receipts.find_receipt`, None for none), when the answer already holds `taken`
    charts, or the first reason it is refused, in this order: the answer holds its most
    charts; no receipt is named; the receipt's rows were cut; a set its query tests for a
    label was cut (`QueryReceipt.misassigned`); a named column is not the receipt's; a
    read was cut and the y column is no count (`QueryReceipt.counts`); the y column holds
    no number, or a value that is not one (an arc's, one below zero); more rows than one
    chart plots; more series than one chart draws."""

    def drop(reason: DropReason) -> ChartDropped:
        return ChartDropped(title=decl.title, reason=reason)

    if taken >= limits.per_answer:
        return drop("too_many_charts")
    if receipt is None:
        return drop("unknown_receipt")
    if receipt.rows_cut:
        # A chart missing groups misleads: the model aggregates further instead.
        return drop("rows_cut")
    if receipt.misassigned:
        # A count can be too high as well as too low, so no chart and no lower bound.
        return drop("counts_misassigned")
    named = [decl.x, decl.y] if decl.color is None else [decl.x, decl.y, decl.color]
    if not set(named) <= set(receipt.columns):
        return drop("missing_column")
    y_at = receipt.columns.index(decl.y)
    if receipt.read_cut and not receipt.counts[y_at]:
        # Over a cut read only a count is a lower bound; an average, a sum or a column whose
        # measure is not known is neither.
        return drop("partial_values")
    if not _plottable([row[y_at] for row in receipt.rows], arc=decl.mark == "arc"):
        return drop("non_numeric")
    if len(receipt.rows) > limits.max_points:
        return drop("too_many_points")
    split = decl.x if decl.mark == "arc" else decl.color
    if split is not None:
        at = receipt.columns.index(split)
        if len({canonical_json(row[at]) for row in receipt.rows}) > limits.max_series:
            return drop("too_many_series")
    # Past the checks above, a cut read's y is a count, which the cut can only lower.
    title = decl.title + (LOWER_BOUND_NOTE if receipt.read_cut else "")
    return AssistantChart(
        title=title,
        mark=decl.mark,
        x=decl.x,
        y=decl.y,
        color=decl.color,
        receipt=receipt.digest,
        points=len(receipt.rows),
        lower_bound=receipt.read_cut,
        spec=vega_lite(receipt, decl, title),
    )


def declare(raw: Mapping[str, Any], charting: Charting) -> dict[str, Any]:
    """Apply one `loom_chart` call's arguments to the answer's `charting`, and the result
    the model reads: the chart's title, points and lower bound, or a refusal with its
    reason. A refusal of a title is kept until a declaration of that title is accepted,
    so a corrected declaration clears it, and never once a chart holds the title; the
    same chart declared again is one chart."""
    try:
        decl = ChartDeclaration.model_validate(raw)
    except ValidationError as e:
        reason = _schema_reason(e)
        title = raw.get("title")
        if reason and isinstance(title, str) and 0 < len(title) <= CHART_TITLE_MAX:
            charting.refuse(ChartDropped(title=title, reason=reason))
        return _refusal(reason)
    receipt = receipts.find_receipt(charting.receipts, decl.receipt)
    key = _declaration_key(decl, receipt)
    if (chart := charting.accepted.get(key)) is not None:
        return _accepted(chart)
    outcome = check(decl, receipt, len(charting.charts), charting.limits)
    if isinstance(outcome, ChartDropped):
        charting.refuse(outcome)
        return _refusal(outcome.reason)
    charting.draw(key, outcome)
    return _accepted(outcome)


def vega_lite(receipt: QueryReceipt, decl: ChartDeclaration, title: str) -> dict[str, Any]:
    """The Vega-Lite v5 spec of `decl` over `receipt`: one inline value per row, in order,
    under the fixed keys `x`, `y` and `color`, so a column name holding a dot or a bracket
    is never read as a field path, and each value as the row holds it; a y, or an x on a
    number scale, written as text is parsed as a number by the spec. It holds no URL, no
    named dataset and no transform."""
    columns = receipt.columns
    x_at, y_at = columns.index(decl.x), columns.index(decl.y)
    color_at = None if decl.color is None else columns.index(decl.color)
    values = [
        {"x": row[x_at], "y": row[y_at]}
        if color_at is None
        else {"x": row[x_at], "y": row[y_at], "color": row[color_at]}
        for row in receipt.rows
    ]
    y = {"field": "y", "type": "quantitative", "title": decl.y}
    encoding: dict[str, Any]
    # The axes on a number scale, each by its column.
    quantitative = {"y": y_at}
    if decl.mark == "arc":
        encoding = {
            "theta": y,
            "color": {"field": "x", "type": "nominal", "sort": None, "title": decl.x},
        }
    else:
        x = _x_encoding(decl.mark, receipt.kinds[x_at], decl.x)
        if x["type"] == "quantitative":
            quantitative["x"] = x_at
        encoding = {"x": x, "y": y}
        if decl.color is not None:
            encoding["color"] = {"field": "color", "type": "nominal", "title": decl.color}
            if decl.mark == "bar":
                # Bars of one x side by side, one per series.
                encoding["xOffset"] = {"field": "color"}
    data: dict[str, Any] = {"values": values}
    # Vega-Lite parses an inline value implicitly only on a temporal field, so a number
    # written as text, as a query returns a decimal, is parsed here on a number scale.
    parse = {
        axis: "number"
        for axis, at in quantitative.items()
        if any(isinstance(row[at], str) for row in receipt.rows)
    }
    if parse:
        data["format"] = {"parse": parse}
    return {
        "$schema": VEGA_LITE_V5,
        "title": title,
        "data": data,
        "mark": {"type": decl.mark},
        "encoding": encoding,
    }


def _x_encoding(mark: ChartMark, kind: receipts.Kind, column: str) -> dict[str, Any]:
    """The x axis: in the receipt's order for a bar and for a line or point over text; on
    a time or number scale for a line or point over dates or numbers."""
    if mark != "bar" and kind == "temporal":
        return {"field": "x", "type": "temporal", "title": column}
    if mark != "bar" and kind == "number":
        return {"field": "x", "type": "quantitative", "title": column}
    return {"field": "x", "type": "ordinal", "sort": None, "title": column}


def _plottable(values: list[Any], *, arc: bool) -> bool:
    """Whether a y column can be drawn: at least one value that is not null, and each such
    value a finite number, at least zero for an arc, whose slices cannot be negative."""
    present = [v for v in values if v is not None]
    numbers = [n for v in present if (n := _number(v)) is not None]
    if not present or len(numbers) < len(present):
        return False
    return not arc or all(n >= 0 for n in numbers)


def _number(value: Any) -> int | float | None:
    """`value` as a finite number: an int or a float that is no bool, or text written as
    a decimal number (`NUMBER`); None for any other."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and NUMBER.fullmatch(value):
        value = float(value)
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


# The reason a declaration that fails its schema is refused with, by the field the failure
# names; a failure on any other field, or on the whole declaration, names no reason.
_SCHEMA_REASONS: Final[Mapping[str, DropReason]] = {
    "receipt": "unknown_receipt",
    "x": "missing_column",
    "y": "missing_column",
    "color": "missing_column",
}


def _schema_reason(e: ValidationError) -> DropReason | None:
    found = {_SCHEMA_REASONS.get(str(err["loc"][0])) if err["loc"] else None for err in e.errors()}
    if None in found:
        return None
    return "unknown_receipt" if "unknown_receipt" in found else "missing_column"


def _title_key(title: str) -> str:
    """A title as a refusal is kept by: case and spacing do not make another chart."""
    return " ".join(title.casefold().split())


def _declaration_key(decl: ChartDeclaration, receipt: QueryReceipt | None) -> DeclarationKey:
    """`decl`'s key, by the digest of `receipt`, the one it names, else by its reference."""
    digest = receipts.bare(receipt.digest if receipt else decl.receipt)
    return DeclarationKey(
        digest, decl.mark, decl.x, decl.y, decl.color or "", _title_key(decl.title)
    )


def _accepted(chart: AssistantChart) -> dict[str, Any]:
    return {
        "chart": {"title": chart.title, "points": chart.points, "lower_bound": chart.lower_bound}
    }


# The fixed words of each refusal the model reads: never its own text, never a limit.
REFUSALS: Final[Mapping[DropReason | None, str]] = {
    "unknown_receipt": (
        "No query result of this answer has that receipt. Use the receipt a query result "
        "carries: sql_digest, a live call's receipt.digest, or loom_receipt."
    ),
    "missing_column": (
        "A named column is not in that query result. Use its column names exactly as returned."
    ),
    "non_numeric": (
        "The y column must hold numbers (an arc needs numbers of zero or more). Chart a "
        "numeric column."
    ),
    "too_many_points": (
        "The result has more rows than one chart may plot. Aggregate further in the query."
    ),
    "too_many_series": (
        "The chart would draw more series than one chart may. Group fewer values or drop color."
    ),
    "too_many_charts": "This answer already holds the most charts it may declare.",
    "rows_cut": (
        "The query result was cut, so a chart would miss rows. Aggregate further so every "
        "row is returned."
    ),
    "counts_misassigned": (
        "A set the query tests for a label was cut, so a document it lost is counted under "
        "a later label and a count can be too high. Give each tested set the filters of the "
        "set after FROM so that it is not cut, or chart a result that tests no cut set."
    ),
    "partial_values": (
        "The result rests on a read that was cut (a document set or dataset, or a live call "
        "that answered partial) and the y column is not known to be a count, so its values "
        "cover only the rows read and are no bound. Chart a count, or narrow the read so "
        "that it is not cut."
    ),
    None: "The declaration does not match the loom_chart schema.",
}


def _refusal(reason: DropReason | None) -> dict[str, Any]:
    """A refused declaration's result: the shape of a refusal the model can correct, with
    the reason it would be left out for (`invalid_declaration` for none)."""
    return {
        "error": {
            "code": "VALIDATION_FAILED",
            "reason": reason or "invalid_declaration",
            "message": REFUSALS[reason],
        }
    }


__all__ = [
    "CHART_TOOL",
    "REFUSALS",
    "VEGA_LITE_V5",
    "ChartDeclaration",
    "ChartLimits",
    "Charting",
    "DeclarationKey",
    "annotate",
    "chart_descriptor",
    "check",
    "declare",
    "offered",
    "vega_lite",
]
