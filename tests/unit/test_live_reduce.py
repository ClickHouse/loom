"""Reduction plans: each rule a plan is checked by, in order, with the sentence, the field
it names and the column names that field may take; the kind of every column type and the
aggregates it serves; the output types; and the wire bounds, which refuse the whole
request."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from server.live.api.models import LiveCallIn, LiveQueryInput, ReducePlan
from server.live.app.query import reduction_of
from server.live.domain import outcomes
from server.live.domain.jsonrows import normalise
from server.live.domain.reduce import (
    AVAILABLE_MAX,
    Aggregate,
    Order,
    Plan,
    ReduceRefusal,
    Resolved,
    as_json,
    kind_of,
    of_nothing,
    resolve,
    row_of,
)

_COLUMNS = (
    ("status", "LowCardinality(String)"),
    ("n", "UInt64"),
    ("delta", "Int32"),
    ("price", "Nullable(Decimal(18, 4))"),
    ("ratio", "Float64"),
    ("seen", "DateTime64(3)"),
    ("tags", "Array(String)"),
)
_NAMES = tuple(name for name, _ in _COLUMNS)


def _plan(
    group_by: tuple[str, ...] = (),
    aggregates: tuple[tuple[str, str | None], ...] = (),
    order: tuple[tuple[str, bool], ...] = (),
    limit: int = 1000,
) -> Plan:
    return Plan(
        group_by=group_by,
        aggregates=tuple(Aggregate(fn, column) for fn, column in aggregates),
        order=tuple(Order(column, desc) for column, desc in order),
        limit=limit,
    )


def _refused(plan: Plan, columns: Any = _COLUMNS) -> ReduceRefusal:
    got = resolve(plan, columns)
    assert isinstance(got, ReduceRefusal), got
    return got


def _resolved(plan: Plan, columns: Any = _COLUMNS) -> Resolved:
    got = resolve(plan, columns)
    assert isinstance(got, Resolved), got
    return got


# ---- the rules, in order


def test_a_plan_with_nothing_to_reduce_by_is_refused() -> None:
    got = _refused(_plan())
    assert (got.field, got.value) == ("reduce", None)
    assert got.sentence == "Send group_by, aggregates or both."
    assert got.available == _NAMES


def test_a_group_column_the_result_lacks_is_refused_with_its_columns() -> None:
    got = _refused(_plan(("stauts",), (("count", None),)))
    assert (got.field, got.value) == ("group_by", "stauts")
    assert got.sentence == (
        "stauts is not a column of this result. Its columns: "
        "status, n, delta, price, ratio, seen, tags."
    )
    assert got.available == _NAMES


def test_an_aggregate_column_the_result_lacks_is_refused() -> None:
    got = _refused(_plan(aggregates=(("count", None), ("sum", "m"))))
    assert (got.field, got.value) == ("aggregates[1].column", "m")


def test_unknown_names_are_found_before_a_missing_column() -> None:
    got = _refused(_plan(aggregates=(("sum", None), ("max", "nope"))))
    assert (got.field, got.value) == ("aggregates[1].column", "nope")


def test_every_function_but_count_needs_a_column() -> None:
    got = _refused(_plan(aggregates=(("count", None), ("avg", None))))
    assert (got.field, got.value) == ("aggregates[1].column", None)
    assert got.sentence == "avg needs a column."


_TEXT_SERVES = "count, min, max and uniq"


@pytest.mark.parametrize(
    ("fn", "column", "type_", "served"),
    [
        ("sum", "status", "LowCardinality(String)", _TEXT_SERVES),
        ("avg", "seen", "DateTime64(3)", _TEXT_SERVES),
    ]
    + [(fn, "tags", "Array(String)", "count and uniq") for fn in ("sum", "min", "max", "avg")],
)
def test_a_function_its_column_kind_does_not_serve_is_refused_with_those_it_does(
    fn: str, column: str, type_: str, served: str
) -> None:
    got = _refused(_plan(aggregates=((fn, column),)))
    assert (got.field, got.value) == ("aggregates[0].fn", fn)
    assert got.sentence == f"{fn} is not served over {column} ({type_}); {served} are."


def test_an_output_name_twice_is_refused() -> None:
    got = _refused(_plan(aggregates=(("count", None), ("sum", "n"), ("count", None))))
    assert (got.field, got.value) == ("aggregates[2]", "count")
    assert got.sentence == "count appears twice in the reduced result; drop one of them."
    group = _refused(_plan(("status", "status")))
    assert (group.field, group.value) == ("group_by", "status")
    # A column named like an aggregate's output clashes with it.
    clash = _refused(_plan(("count",), (("count", None),)), [("count", "UInt64")])
    assert (clash.field, clash.value) == ("aggregates[0]", "count")


def test_an_order_item_names_an_output_column() -> None:
    got = _refused(_plan(("status",), (("count", None),), (("n", False),)))
    assert (got.field, got.value) == ("order[0].column", "n")
    assert got.sentence == "order names n, which is not a group_by column or an aggregate."
    # The names an order item may take are the reduced result's, not the input's.
    assert got.available == ("status", "count")


def test_a_refusal_lists_the_first_columns_and_cuts_long_names() -> None:
    columns = [(f"c{i}", "String") for i in range(AVAILABLE_MAX + 6)]
    got = _refused(_plan(("x" * 200,)), columns)
    assert got.available == tuple(f"c{i}" for i in range(AVAILABLE_MAX))
    assert got.value == "x" * 200
    assert got.sentence.startswith("x" * 64 + " is not a column")


# ---- kinds and output types


@pytest.mark.parametrize(
    ("type_", "kind", "scale"),
    [
        ("Int8", "int", None),
        ("Int64", "int", None),
        ("Nullable(Int32)", "int", None),
        ("UInt8", "uint", None),
        ("LowCardinality(Nullable(UInt64))", "uint", None),
        ("Float32", "float", None),
        ("Float64", "float", None),
        ("Decimal(18, 4)", "decimal", 4),
        ("Decimal(38, 10)", "decimal", 10),
        ("Decimal(9)", "decimal", 0),
        ("Decimal32(2)", "decimal", 2),
        ("Decimal64(6)", "decimal", 6),
        ("Decimal128(20)", "decimal", 20),
        ("String", "string", None),
        ("LowCardinality(String)", "string", None),
        ("FixedString(16)", "string", None),
        ("Enum8('a' = 1, 'b' = 2)", "string", None),
        ("Enum16('a' = 1)", "string", None),
        ("UUID", "string", None),
        ("IPv4", "string", None),
        ("IPv6", "string", None),
        ("Date", "string", None),
        ("Date32", "string", None),
        ("DateTime", "string", None),
        ("DateTime('UTC')", "string", None),
        ("DateTime64(3)", "string", None),
        ("DateTime64(6, 'UTC')", "string", None),
        ("Bool", "other", None),
        ("Int128", "other", None),
        ("UInt256", "other", None),
        ("Decimal(76, 2)", "other", None),
        ("Decimal256(2)", "other", None),
        ("Array(UInt64)", "other", None),
        ("Map(String, UInt64)", "other", None),
        ("Tuple(a UInt8, b String)", "other", None),
        ("JSON", "other", None),
    ],
)
def test_each_column_type_has_its_kind(type_: str, kind: str, scale: int | None) -> None:
    assert kind_of(type_) == (kind, scale)


@pytest.mark.parametrize(
    ("fn", "column", "out", "out_type"),
    [
        ("count", "tags", "count_tags", "UInt64"),
        ("uniq", "tags", "uniq_tags", "UInt64"),
        ("sum", "delta", "sum_delta", "Nullable(Int128)"),
        ("sum", "n", "sum_n", "Nullable(UInt128)"),
        ("sum", "ratio", "sum_ratio", "Nullable(Float64)"),
        ("sum", "price", "sum_price", "Nullable(Decimal(38, 4))"),
        ("avg", "price", "avg_price", "Nullable(Float64)"),
        ("avg", "n", "avg_n", "Nullable(Float64)"),
        ("min", "delta", "min_delta", "Nullable(Int64)"),
        ("max", "n", "max_n", "Nullable(UInt64)"),
        ("max", "price", "max_price", "Nullable(Decimal(38, 4))"),
        ("min", "seen", "min_seen", "Nullable(DateTime64(3))"),
        ("max", "status", "max_status", "Nullable(String)"),
    ],
)
def test_each_aggregate_has_its_output_name_and_type(
    fn: str, column: str, out: str, out_type: str
) -> None:
    got = _resolved(_plan(aggregates=((fn, column),)))
    assert got.columns == ((out, out_type),)


def test_positions_are_one_based_and_columns_list_the_groups_first() -> None:
    got = _resolved(
        _plan(
            ("seen", "status"),
            (("sum", "price"), ("count", None)),
            (("count", True), ("status", False)),
            limit=5,
        )
    )
    assert [(g.name, g.position, g.kind) for g in got.groups] == [
        ("seen", 6, "string"),
        ("status", 1, "string"),
    ]
    assert [(a.out, a.position, a.scale) for a in got.aggregates] == [
        ("sum_price", 4, 4),
        ("count", None, None),
    ]
    assert got.order == (("a1", True), ("g1", False))
    assert got.limit == 5
    assert got.columns == (
        ("seen", "DateTime64(3)"),
        ("status", "LowCardinality(String)"),
        ("sum_price", "Nullable(Decimal(38, 4))"),
        ("count", "UInt64"),
    )


def test_a_name_twice_in_the_result_reads_its_first_column() -> None:
    got = _resolved(_plan(("a",)), [("a", "String"), ("a", "UInt64")])
    assert got.groups[0].position == 1


def test_count_of_a_column_counts_its_values() -> None:
    got = _resolved(_plan(aggregates=(("count", "price"),)))
    assert [(a.out, a.position) for a in got.aggregates] == [("count_price", 4)]


# ---- rows


def test_times_are_written_at_one_width_so_their_text_sorts_as_they_do() -> None:
    """min, max and the order of a time column compare its text."""
    noon = datetime(2026, 1, 1, 12, tzinfo=UTC)
    later = noon + timedelta(milliseconds=500)
    assert [normalise(later), normalise(noon)] == [
        "2026-01-01T12:00:00.500000Z",
        "2026-01-01T12:00:00.000000Z",
    ]
    assert normalise(noon) < normalise(later)
    assert normalise(time(12)) < normalise(time(12, 0, 0, 500_000))


def test_a_row_parses_its_group_keys_and_normalises_its_aggregates() -> None:
    from decimal import Decimal

    got = _resolved(_plan(("status", "n"), (("sum", "price"), ("sum", "delta"))))
    raw = ('"open"', "18446744073709551615", Decimal("12.3400"), 2**70)
    assert row_of(got, raw) == ("open", 18446744073709551615, "12.3400", str(2**70))
    assert row_of(got, ("null", "3", None, 5)) == (None, 3, None, 5)


def test_a_result_with_no_row_reduces_to_zero_counts_or_no_group() -> None:
    whole = _resolved(_plan(aggregates=(("count", None), ("uniq", "n"), ("sum", "n"))))
    assert of_nothing(whole) == ((0, 0, None),)
    grouped = _resolved(_plan(("status",), (("count", None),)))
    assert of_nothing(grouped) == ()


# ---- the wire


def test_the_plan_digests_as_the_wire_writes_it_with_its_defaults() -> None:
    wire = ReducePlan.model_validate(
        {"group_by": ["status"], "aggregates": [{"fn": "count"}], "order": [{"column": "count"}]}
    )
    assert as_json(reduction_of(wire)) == wire.model_dump(mode="json")
    assert as_json(reduction_of(wire))["limit"] == 1000


@pytest.mark.parametrize(
    "plan",
    [
        {"group_by": ["x" * 257]},
        {"group_by": [""]},
        {"group_by": [f"c{i}" for i in range(17)]},
        {"aggregates": [{"fn": "count"}] * 17},
        {"order": [{"column": "count"}] * 5},
        {"limit": 0},
        {"limit": 10_001},
        {"aggregates": [{"fn": "median", "column": "n"}]},
        {"aggregates": [{"fn": "count", "column": "n", "where": "x"}]},
        {"group_by": ["status"], "having": "x"},
    ],
)
def test_a_plan_past_a_wire_bound_fails_the_model(plan: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        LiveCallIn.model_validate({"op": "team/events/daily", "reduce": plan})


def test_a_handle_reduction_reads_every_row() -> None:
    handle = "lh_t5m2k0_" + "0" * 32
    plan = {"group_by": ["status"]}
    ok = LiveQueryInput.model_validate({"org": "acme", "handle": handle, "reduce": plan})
    assert ok.reduce is not None
    LiveQueryInput.model_validate(
        {"org": "acme", "handle": handle, "reduce": plan, "format": "table"}
    )
    for extra in ({"offset": 10}, {"limit": 5}):
        with pytest.raises(ValidationError, match="reduce reads every row of the handle"):
            LiveQueryInput.model_validate(
                {"org": "acme", "handle": handle, "reduce": plan, **extra}
            )
    with pytest.raises(ValidationError, match="reduce goes only with handle"):
        LiveQueryInput.model_validate(
            {"org": "acme", "calls": [{"op": "team/events/daily"}], "reduce": plan}
        )


def test_every_reduction_sentence_is_a_fixed_one() -> None:
    assert outcomes.reduce_whole_text("max_rows") == (
        "reduce works on the whole result; drop max_rows."
    )
    assert "{retry_after_s}" in outcomes.REDUCE_UNSTORED
    assert outcomes.REDUCE_ROUTED.format(name="composite") == (
        "A composite operation does not reduce its rows; drop reduce."
    )
