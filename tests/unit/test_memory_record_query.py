"""Unit tests for the pure memory.record.query SQL builder.

Covers the additive `predicates` surface (numeric/bool/string comparisons +
value_state / negative queries) and the legacy `filters` map, asserting that
every caller value is parameterized (never interpolated) and field names are
validated. Predicates collapse to a single LEFT JOIN + GROUP BY + one
`sumIf(...) > 0` HAVING term each (not N IN-subqueries), and every table
reference uses the CH-valid `AS <alias> FINAL` ordering.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import label_scope
from server.memory.api.models_records import MemoryRecordQueryInput, RecordPredicate
from server.memory.app import records
from server.memory.store import record_query

# The plain scope of the namespace `_inp` names: nothing of it is left out.
_LABEL = label_scope.LabelScope(("n",))


def _build_record_query(input: MemoryRecordQueryInput) -> tuple[str, dict]:
    return record_query._build_record_query(input, _LABEL)


def _build_record_query_at(
    input: MemoryRecordQueryInput, record_ns: int, world: datetime | None
) -> tuple[str, dict]:
    return record_query._build_record_query_at(input, record_ns, world, _LABEL)


def _inp(**kw) -> MemoryRecordQueryInput:
    base = {"org": "o", "namespace": "n", "schema_name": "s"}
    base.update(kw)
    return MemoryRecordQueryInput(**base)


def test_legacy_filters_are_parameterized() -> None:
    sql, params = _build_record_query(_inp(filters={"city": "NYC"}))
    assert "f.value_string = {v0:String}" in sql
    assert "sumIf(1, f.field_name = {fn0:String}" in sql
    assert params["fn0"] == "city"
    assert params["v0"] == "NYC"
    # the value must NOT be inlined into the SQL text
    assert "'NYC'" not in sql


def test_numeric_predicate_gt() -> None:
    sql, params = _build_record_query(
        _inp(predicates=[RecordPredicate(field="age", op="gt", number=30)])
    )
    assert "f.value_number > {v0:Float64}" in sql
    assert "f.value_state = 'value'" in sql
    assert params["v0"] == 30.0


def test_bool_predicate_eq() -> None:
    sql, params = _build_record_query(
        _inp(predicates=[RecordPredicate(field="active", boolean=True)])
    )
    assert "f.value_bool = {v0:Bool}" in sql
    assert params["v0"] is True


def test_string_ne_predicate() -> None:
    # `ne` is a presence-AND-differs test: the field must exist with a concrete
    # value (value_state='value') whose value != the target. NOT an equality flip.
    sql, params = _build_record_query(
        _inp(predicates=[RecordPredicate(field="status", op="ne", string="closed")])
    )
    assert "f.value_string != {v0:String}" in sql
    assert "f.value_state = 'value'" in sql
    assert ") > 0" in sql
    assert params["v0"] == "closed"


def test_value_state_negative_query() -> None:
    sql, _ = _build_record_query(
        _inp(predicates=[RecordPredicate(field="email", value_state="unknown")])
    )
    assert "f.value_state = 'unknown'" in sql
    # a state-only predicate compares no value column
    assert "value_number" not in sql
    assert "f.value_string" not in sql


def test_filters_and_predicates_get_distinct_params() -> None:
    sql, params = _build_record_query(
        _inp(
            filters={"city": "NYC"},
            predicates=[RecordPredicate(field="age", op="gte", number=18)],
        )
    )
    assert params["fn0"] == "city" and params["fn1"] == "age"
    assert "{v0:String}" in sql and "{v1:Float64}" in sql


def test_predicate_query_is_single_join_not_n_subqueries() -> None:
    sql, _ = _build_record_query(
        _inp(
            predicates=[
                RecordPredicate(field="age", op="gte", number=18),
                RecordPredicate(field="city", string="NYC"),
            ]
        )
    )
    # one JOIN over the field table, not one IN-subquery per predicate
    assert sql.count("loom.memory_record_fields") == 1
    assert "LEFT JOIN loom.memory_record_fields AS f FINAL" in sql
    assert "FROM loom.memory_records AS r FINAL" in sql
    assert "GROUP BY r.record_id" in sql
    assert sql.count("sumIf(1, f.field_name") == 2  # one HAVING term per predicate


def test_zero_predicate_query_has_no_join_or_group_by() -> None:
    sql, _ = _build_record_query(_inp())
    assert "FROM loom.memory_records AS r FINAL" in sql
    assert "JOIN" not in sql
    assert "GROUP BY" not in sql
    assert "HAVING" not in sql


def test_alias_precedes_final_for_ch_validity() -> None:
    # `FROM t FINAL AS r` is a SYNTAX_ERROR on ClickHouse 26.4; alias must precede FINAL.
    for sql in (
        _build_record_query(_inp())[0],
        _build_record_query(_inp(filters={"city": "NYC"}))[0],
    ):
        assert "FINAL AS" not in sql
        assert "AS r FINAL" in sql


def test_empty_predicate_rejected() -> None:
    with pytest.raises(HTTPException):
        _build_record_query(_inp(predicates=[RecordPredicate(field="x")]))


def test_bad_field_name_rejected() -> None:
    with pytest.raises(HTTPException):
        _build_record_query(_inp(filters={"bad-name!": "x"}))


def test_bad_predicate_field_name_rejected() -> None:
    with pytest.raises(HTTPException):
        _build_record_query(_inp(predicates=[RecordPredicate(field="1bad", number=1)]))


@pytest.mark.parametrize(
    "named",
    [
        {"filters": {"amount\n": "1"}},
        {"predicates": [RecordPredicate(field="amount\n", number=1)]},
    ],
)
def test_a_field_name_with_a_final_newline_is_refused(named: dict) -> None:
    # `$` alone matches before a final newline.
    with pytest.raises(HTTPException) as exc:
        _build_record_query(_inp(**named))
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "BAD_FIELD_NAME"


@pytest.mark.parametrize("place", ["filters", "predicates"])
@pytest.mark.parametrize(
    ("name", "written"),
    [
        pytest.param("bad-name!", "'bad-name!'", id="ordinary"),
        pytest.param("amount\n", r"'amount\n'", id="final-newline"),
        pytest.param("on-call's", r"'on-call\x27s'", id="quote"),
        pytest.param("amount\ufe0f", r"'amount\ufe0f'", id="variation-selector"),
        pytest.param("", "(name not shown)", id="empty"),
        pytest.param("f" * 2_047, "(name not shown)", id="past-the-bound"),
    ],
)
def test_a_refused_field_name_is_written_as_one_quoted_name(
    monkeypatch: pytest.MonkeyPatch, place: str, name: str, written: str
) -> None:
    """Fails when `memory.record.query` writes a field name it refuses, a key of `filters`
    or a predicate's `field`, outside `quoted_name`: the message holds it whole between
    single quotes with a quote mark and a character that renders as nothing written as
    its escape, or says the name is not shown, so its length does not follow the name's."""

    async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
        return _LABEL

    monkeypatch.setattr(records.label_scope, "scope", scope)
    named: dict[str, Any] = (
        {"filters": {name: "1"}}
        if place == "filters"
        else {"predicates": [RecordPredicate(field=name, number=1)]}
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(records.handle_memory_record_query(_inp(**named)))
    assert exc.value.status_code == 400
    assert exc.value.detail == {"code": "BAD_FIELD_NAME", "message": f"invalid field {written}"}


def test_the_builder_with_no_time_field_reads_the_current_records() -> None:
    """A time field is the other builder's: this one reads `loom.memory_records` and
    binds no instant, whatever the input carries."""
    from datetime import UTC, datetime

    sql, params = _build_record_query(_inp(as_of=datetime(2026, 1, 1, tzinfo=UTC)))
    assert "loom.memory_records AS r FINAL" in sql and "memory_record_versions" not in sql
    assert "as_of" not in params and "k" not in params


_K = 1_700_000_000_000_000_999


def test_at_a_record_time_the_source_is_each_records_newest_row_at_the_bound() -> None:
    """The record basis reads the version history: each record's newest row at or below
    the bound, through a tuple so a null column is not taken from an older row, and
    serves what the query with no time field serves."""
    sql, params = _build_record_query_at(_inp(), _K, None)
    assert "FROM loom.memory_record_versions FINAL" in sql and "loom.memory_records " not in sql
    assert "argMaxIf(tuple(memory_id, record_json, status, valid_at, valid_to" in sql
    assert "version <= {k:UInt64}) AS s" in sql
    assert "HAVING first_version <= {k:UInt64}" in sql
    assert "minIf(version, version > {k:UInt64}) AS next_version" in sql
    assert "WHERE r.status = 'active' AND r.tombstoned_at IS NULL " in sql
    assert "ORDER BY r.version DESC, r.record_id LIMIT {lim:UInt32}" in sql
    assert "LIMIT 1 BY" not in sql and "as_of" not in params
    assert params["k"] == _K and params["lim"] == 101
    assert "CAST(NULL AS Nullable(String)) AS valid_basis" in sql


def test_about_a_world_time_one_record_decides_each_logical_key() -> None:
    """The world basis: among the records that had started, the one first written last
    decides its key, a record with no key decides itself, and the decider is served
    while it holds, its end half-open."""
    from datetime import UTC, datetime

    world = datetime(2026, 1, 1, tzinfo=UTC)
    sql, params = _build_record_query_at(_inp(), _K, world)
    assert "coalesce(a.valid_at, a.created_at) <= {as_of:DateTime}" in sql
    assert "ORDER BY a.first_version DESC, a.record_id DESC" in sql
    assert "LIMIT 1 BY a.namespace, a.memory_key," in sql
    assert "if(a.memory_key = '', a.record_id," in sql
    assert "r.status IN ('active', 'superseded') AND r.tombstoned_at IS NULL" in sql
    assert "(r.valid_to IS NULL OR r.valid_to > {as_of:DateTime})" in sql
    assert "r.valid_to >= {as_of:DateTime}" not in sql
    assert "if(r.valid_at IS NULL, 'first_write', 'stated') AS valid_basis" in sql
    assert params["as_of"] == world and params["k"] == _K


def test_predicates_at_a_time_keep_the_terms_of_the_plain_query() -> None:
    """The filters and predicates select by the field rows with the terms the query with
    no time field uses, every value bound."""
    input = _inp(
        filters={"city": "NYC"},
        predicates=[RecordPredicate(field="age", op="gte", number=21)],
    )
    plain, plain_params = _build_record_query(input)
    sql, params = _build_record_query_at(input, _K, None)
    having = plain.split("HAVING ", 1)[1].split(" ORDER BY", 1)[0]
    assert having in sql
    assert "FROM loom.memory_record_fields AS f FINAL" in sql and "GROUP BY f.record_id" in sql
    assert "NYC" not in sql and "21" not in sql
    assert {k: v for k, v in params.items() if k not in ("k", "lk_n")} == plain_params
    with pytest.raises(HTTPException):
        _build_record_query_at(_inp(filters={"bad-name!": "x"}), _K, None)


def test_a_record_rewritten_since_the_bound_is_judged_by_the_json_it_served() -> None:
    """Fails when a record whose JSON changed after the bound is judged by its current
    field rows, or one whose JSON did not change by anything else."""
    input = _inp(
        filters={"city": "NYC"},
        predicates=[
            RecordPredicate(field="age", op="gte", number=21),
            RecordPredicate(field="email", value_state="unknown"),
        ],
    )
    sql, params = _build_record_query_at(input, _K, None)
    assert "argMax(cityHash64(record_json), version) AS latest_hash" in sql
    rows, held = sql.split("if(cityHash64(r.record_json) = r.latest_hash, ", 1)[1].split(", (", 1)
    assert rows.startswith("r.record_id IN (") and "f.value_string = {v0:String}" in rows
    assert "JSONExtractString(r.record_json, {fn0:String})" in held
    assert "= {v0:String}" in held and ">= {v1:Float64}" in held and "f." not in held
    # The JSON holds no unknown state: an empty field reads absent.
    assert "'absent', 'value') = 'unknown'" in held
    assert "NYC" not in sql and params["fn2"] == "email"


def test_a_read_for_an_audience_reads_the_records_of_no_one_user() -> None:
    """`shared` keeps the records written for no one user, beside the request's label
    condition, and names each row's update time and writer's user, which the count of what
    an audience withheld compares; without it every writer's records are read, by id and
    key alone."""
    for predicates in ([], [RecordPredicate(field="age", op="gt", number=3)]):
        plain, _ = _build_record_query(_inp(predicates=predicates))
        shared, params = record_query._build_record_query(
            _inp(predicates=predicates), _LABEL, shared=True
        )
        assert "r.user_id = '-'" in shared and "r.user_id = '-'" not in plain
        assert "r.updated_at AS updated_at, r.user_id AS user_id" in shared
        assert " AS user_id" not in plain
        assert params["ls_t0"] == "n"
    assert "GROUP BY r.record_id, r.memory_key, r.updated_at, r.user_id HAVING" in shared


def test_the_audience_cost_reads_the_withheld_sets_and_the_records_of_one_user() -> None:
    """The cost of an audience: the records of the label sets it withheld, under a
    condition of its own parameters, and those of one user under the request's own, with
    the page's filters, order and bound. Fails when a withheld set's condition shares the
    request's parameters, or the cost reads the shared records the page served."""
    scope = label_scope.LabelScope(
        ("n",), shadows={"n~derived": (3,)}, withhold={"n~derived": (7,)}
    )
    input = _inp(filters={"city": "NYC"}, limit=5)
    sql, params = record_query.build_audience_cost(input, scope)
    page, _ = record_query._build_record_query(input, scope, shared=True)
    held = label_scope.namespaces_sql(label_scope.withheld_scope(scope), {}, alias="r", prefix="lw")
    served = label_scope.namespaces_sql(scope, {}, alias="r")
    assert f"({held} OR ({served} AND r.user_id != '-'))" in sql
    assert (params["lw_s0"], params["lw_l0"]) == ("n~derived", [7])
    assert (params["ls_s0"], params["ls_l0"]) == ("n~derived", [3])
    assert sql.split("GROUP BY", 1)[1] == page.split("GROUP BY", 1)[1]
    assert params["lim"] == 6 and "NYC" not in sql
