"""The statements over a namespace's records: memory.record.query's field
predicates over the typed field rows (one row per record), the count of its
active records, the check of the records whose writer's memory row the request
may not read, what a read for an audience left out of memory.record.query and
memory.record.history (`audience_cost`, `history_audience_cost`), and the conflicts
between the field values of records the request reads (`record_conflicts`). A read that
an erasure's fence holds users or the decision extractor for leaves their records out
(`_unfenced`). The statements of `_build_record_query`, `_build_record_query_at`,
`build_audience_cost`, `record_history_start` and `history_audience_cost`, and a record
history's through `not_high_versions`, leave out the record of a memory whose row is
`high` in any version (`_not_high`), and `record_conflicts` each conflict row that
quotes one (`_high_records`): both take `record_writers.writer_high`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple
from uuid import UUID

from fastapi import HTTPException

from server.core import label_scope, pg, request_work
from server.core.ch import caller_shaped, decision_reads
from server.core.listed_names import quoted_name
from server.core.naming import key_names
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.memory.domain import decision_schema
from server.memory.domain.record_kinds import NON_DECISION_KINDS, ends_at_valid_to
from server.memory.domain.record_values import FIELD_RE, TRUE_TOKENS
from server.memory.domain.record_writers import writer_high
from server.memory.domain.temporal_sql import record_holds_sql
from server.memory.store import pg_records
from server.memory.store.reads import label_heads_by_identity_keys
from server.memory.store.rows import as_uuid, identity_key
from server.memory.store.sql import (
    _SEQUENTIAL,
    FINAL_INDEX_MAX_KEYS,
    unfenced_extractor_sql,
    unfenced_user_sql,
)


def _live_record(alias: str = "") -> str:
    """A record a read serves: its active version, not tombstoned."""
    return f"{alias}status = 'active' AND {alias}tombstoned_at IS NULL"


def _judged_records(alias: str = "") -> str:
    """The terms of the records a read judges by their writer's memory row at the key
    (`hidden_records`), over `alias` ('' or a table alias with its dot): each one active,
    with a key, whose own row the request's label condition admits (`/*label*/`, which
    `label_scope.fill` renders over the alias)."""
    label = f"/*label:{alias.rstrip('.')}*/" if alias else "/*label*/"
    return (
        f"{alias}org = {{org:String}} AND {label} AND {alias}memory_key != '' "
        f"AND {_live_record(alias)}"
    )


def _served_at(schema: str, at: str) -> str:
    """What the query with no time field serves of a record `r` of `schema` at the time
    `at`: its live version, while it holds then (`temporal_sql.record_holds_sql`) unless
    the schema is a kind's (`record_kinds.ends_at_valid_to`). The end is not part of
    `_live_record`: a record past it is still judged by its writer's memory row
    (`hidden_records`) and counted among what the namespace holds."""
    live = _live_record("r.")
    return f"{live} AND {record_holds_sql(at, 'r')}" if ends_at_valid_to(schema) else live


# The versions memory.record.history serves: the tombstoned version a decision delete
# wrote, and no other row with tombstoned_at set.
SERVED_VERSIONS: Final = "(status = 'tombstoned' OR tombstoned_at IS NULL)"


_OP_SQL = {"eq": "=", "ne": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}


def _build_record_query(
    input: Any, label: label_scope.LabelScope, *, shared: bool = False
) -> tuple[str, dict[str, Any]]:
    """Build (sql, params) for memory.record.query with no time field: each record `label`
    (the request's label scope of the namespace) admits after FINAL while it is served now
    (`_served_at`), newest update first; with `shared`, those written for no one user alone
    (`user_id` '-'), what a read for an audience serves. While `label` leaves out a
    removal of the namespace, an active record whose writer's memory row at the key the
    request may not read is left out too (`_hidden_by_writer`), before the LIMIT, so the
    page is that of a namespace that never held it. Under any scope the record of a memory
    whose row is `high` in any version is left out the same way (`_not_high`). The
    statement judges the writers' rows either way: it runs with `_WRITER_SETTINGS`, and a
    caller sends it as a decision statement. Pure (no I/O) so the predicate logic is
    unit-testable. Every value is parameterized; field names are validated against
    FIELD_RE; ops and states come from fixed allowlists, so no caller input is
    interpolated into SQL."""
    params = _record_params(input)
    names = label_scope.namespaces_sql(label, params, alias="r")
    if judges_writers(label, input.namespace):
        names += _hidden_by_writer(
            label, input.namespace, params, schema_name=input.schema_name, of="r."
        )
    names += _not_high(input.namespace, params, alias="r")
    if shared:
        names += " AND r.user_id = '-'"
    sql, params = _matching_records(input, names, params, placed=shared)
    sql = label_scope.fill(sql + _WRITER_SETTINGS, label, params, table="loom.memory_records")
    return sql, params


def build_audience_cost(input: Any, label: label_scope.LabelScope) -> tuple[str, dict[str, Any]]:
    """Build (sql, params) for the records a read of memory.record.query for an audience
    left out (`_build_record_query` with `shared`), ordered and bounded as its page is: those
    of the label sets the request's caller reads and its audience does not
    (`label_scope.withheld_scope`), and those written for one user under the request's own
    scope. A row's `user_id` tells them apart: one written for no one user is of a withheld
    set. The record of a memory whose row is `high` in any version is in neither, as the
    page leaves it out (`_not_high`), and the statement runs with `_WRITER_SETTINGS`.
    Pure, as `_build_record_query` is."""
    params = _record_params(input)
    served = label_scope.namespaces_sql(label, params, alias="r")
    withheld = label_scope.withheld_scope(label)
    held = label_scope.namespaces_sql(withheld, params, alias="r", prefix="lw")
    names = f"({held} OR ({served} AND r.user_id != '-'))"
    names += _not_high(input.namespace, params, alias="r")
    sql, params = _matching_records(input, names, params, placed=True)
    return sql + _WRITER_SETTINGS, params


def _record_params(input: Any) -> dict[str, Any]:
    return {"org": input.org, "schema": input.schema_name, "lim": input.limit + 1}


def _matching_records(
    input: Any, names: str, params: dict[str, Any], *, placed: bool = False
) -> tuple[str, dict[str, Any]]:
    """The id and key of each live record of `input`'s schema whose row passes `names` and
    every filter and predicate of `input`, newest update first, `input.limit` + 1 at most;
    with `placed`, its update time and writer's user too, which a read for an audience
    compares with its page. Predicates are AND-composed as one `sumIf(...) > 0` HAVING
    term each (`_predicate_terms`) over a single record/fields JOIN."""
    where = [
        "r.org = {org:String}",
        names,
        "r.schema_name = {schema:String}",
        _served_at(input.schema_name, "now()"),
    ]
    columns = "toString(r.record_id) AS record_id, r.memory_key AS memory_key"
    group = "r.record_id, r.memory_key, r.updated_at"
    if placed:
        columns += ", r.updated_at AS updated_at, r.user_id AS user_id"
        group += ", r.user_id"
    source = f"SELECT {columns} FROM loom.memory_records AS r FINAL "
    order = "ORDER BY r.updated_at DESC, r.record_id LIMIT {lim:UInt32}"
    having = _row_terms(_predicate_terms(input, params))
    if not having:
        # Zero predicates: plain record scan, no JOIN / GROUP BY needed.
        return f"{source}WHERE {' AND '.join(where)} {order}", params
    sql = (
        f"{source}"
        "LEFT JOIN loom.memory_record_fields AS f FINAL "
        "ON r.org = f.org AND r.namespace = f.namespace "
        "AND r.schema_name = f.schema_name AND r.record_id = f.record_id "
        f"WHERE {' AND '.join(where)} "
        f"GROUP BY {group} "
        f"HAVING {' AND '.join(having)} {order}"
    )
    return sql, params


class _Term(NamedTuple):
    """One filter or predicate: the parameter naming its field, and its test over the
    field's value, written over `{state}`, `{text}`, `{number}` and `{flag}`."""

    field: str
    test: str


# A term's value columns over the field rows `f`.
_ROW_COLUMNS: Final = {
    "state": "f.value_state",
    "text": "f.value_string",
    "number": "f.value_number",
    "flag": "f.value_bool",
}


def _row_terms(terms: Sequence[_Term]) -> list[str]:
    """One `sumIf(...) > 0` HAVING term for each term over the field rows `f`."""
    return [
        f"sumIf(1, f.field_name = {{{t.field}:String}} "
        f"AND f.tombstoned_at IS NULL AND {t.test.format(**_ROW_COLUMNS)}) > 0"
        for t in terms
    ]


# The write path's true tokens as a SQL tuple: each is a fixed lowercase word or digit.
_TRUE_SQL: Final = "({})".format(", ".join(f"'{t}'" for t in sorted(TRUE_TOKENS)))


def _json_terms(terms: Sequence[_Term], record_json: str) -> list[str]:
    """Each term over the record JSON `record_json`, which holds a field's value as it was
    written and not its typed row: its text is a string's value, else the JSON text of a
    number or boolean; its number and boolean are read from that text (a boolean's tokens
    as the write path takes them); an empty field is `absent`, since the JSON keeps no
    `unknown` or `rejected` state."""
    out = []
    for t in terms:
        key = f"{record_json}, {{{t.field}:String}}"
        text = (
            f"multiIf(JSONType({key}) = 'String', JSONExtractString({key}), "
            f"JSONType({key}) = 'Null', '', JSONExtractRaw({key}))"
        )
        columns = {
            "state": f"if(trimBoth({text}) = '', 'absent', 'value')",
            "text": text,
            "number": f"toFloat64OrZero({text})",
            "flag": f"lower(trimBoth({text})) IN {_TRUE_SQL}",
        }
        out.append(f"({t.test.format(**columns)})")
    return out


def _predicate_terms(input: Any, params: dict[str, Any]) -> list[_Term]:
    """One term for each filter and predicate of `input`, with their values bound into
    `params`. A `ne` predicate requires the field to be present with a concrete value
    that differs from the target (absent/unknown does not satisfy `ne`)."""
    terms: list[_Term] = []

    def _add_positive(field_param: str, value_clause: str) -> None:
        terms.append(_Term(field_param, value_clause))

    def _add_negative(field_param: str, ne_clause: str) -> None:
        # `ne` only matches a field present with a concrete value that differs
        # from the target — an absent/unknown field does NOT satisfy it.
        terms.append(_Term(field_param, f"{{state}} = 'value' AND {ne_clause}"))

    i = 0
    # Exact-string filters: field == value, value_state='value'.
    for field_name, value in input.filters.items():
        if not FIELD_RE.fullmatch(field_name):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "BAD_FIELD_NAME",
                    "message": f"invalid field {quoted_name(field_name)}",
                },
            )
        fn, vp = f"fn{i}", f"v{i}"
        params[fn] = field_name
        params[vp] = str(value)
        _add_positive(fn, f"{{state}} = 'value' AND {{text}} = {{{{{vp}:String}}}}")
        i += 1

    # Typed predicates: numeric/bool/string comparisons + state/negative queries.
    for pred in input.predicates:
        if not FIELD_RE.fullmatch(pred.field):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "BAD_FIELD_NAME",
                    "message": f"invalid field {quoted_name(pred.field)}",
                },
            )
        op = _OP_SQL.get(pred.op, "=")
        fn = f"fn{i}"
        params[fn] = pred.field
        if pred.number is not None:
            vp = f"v{i}"
            params[vp] = float(pred.number)
            if pred.op == "ne":
                _add_negative(fn, f"{{number}} != {{{{{vp}:Float64}}}}")
            else:
                _add_positive(fn, f"{{state}} = 'value' AND {{number}} {op} {{{{{vp}:Float64}}}}")
        elif pred.boolean is not None:
            vp = f"v{i}"
            params[vp] = bool(pred.boolean)
            if pred.op == "ne":
                _add_negative(fn, f"{{flag}} != {{{{{vp}:Bool}}}}")
            else:
                _add_positive(fn, f"{{state}} = 'value' AND {{flag}} {op} {{{{{vp}:Bool}}}}")
        elif pred.string is not None:
            vp = f"v{i}"
            params[vp] = str(pred.string)
            if pred.op == "ne":
                _add_negative(fn, f"{{text}} != {{{{{vp}:String}}}}")
            else:
                _add_positive(fn, f"{{state}} = 'value' AND {{text}} {op} {{{{{vp}:String}}}}")
        elif pred.value_state is not None:
            # Safe to inline: value_state is constrained by the Literal type.
            _add_positive(fn, f"{{state}} = '{pred.value_state}'")
        else:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "EMPTY_PREDICATE",
                    "message": (f"predicate on {pred.field!r} needs a value or value_state"),
                },
            )
        i += 1
    return terms


# The namespace names alone (`/*key*/`) prune the history before a record's row at the
# bound is chosen, and the whole label condition (`/*label*/`) applies to that row:
# `_build_record_query_at` fills in the request's own (`label_scope.fill`).

# A record's label columns at the bound, while the condition reads them
# (`LabelScope.reads_labels`): `s` carries them behind its other columns
# (`/*label_columns*/`, in `label_scope.DEPENDENT_COLUMNS` order), and `_ROWS_AT_K` names
# them at `/*row_labels*/`. A scope with nothing to leave out selects none.
_ROW_LABELS = ", s.13 AS label_set_id, s.14 AS reach_removed"

# Each record of a schema as it stood at the record bound `k`: `s` is its newest row at
# or below the bound. The columns go through a tuple because `argMax` skips a null
# argument, which would take `valid_to` from an older row than `status`. A record
# first written above the bound is not counted. Its writer is `identity_agent`, `user_id`
# and `session_id`.
_AS_OF_SOURCE = """
    SELECT namespace, memory_key, record_id,
           argMaxIf(tuple(memory_id, record_json, status, valid_at, valid_to, tombstoned_at,
                          created_at, version, user_id, source_class, identity_agent,
                          session_id/*label_columns*/),
                    version, version <= {k:UInt64}) AS s,
           argMax(cityHash64(record_json), version) AS latest_hash,
           min(version) AS first_version,
           minIf(version, version > {k:UInt64}) AS next_version,
           argMax(tombstoned_at IS NOT NULL, version) AS retired_now
    FROM loom.memory_record_versions FINAL
    WHERE org = {org:String} AND /*key*/ AND schema_name = {schema:String}
    GROUP BY namespace, memory_key, record_id
    HAVING first_version <= {k:UInt64}"""

# Each record's row at the bound, with its label columns while the condition reads them.
_ROWS_AT_K = f"""
    SELECT namespace, memory_key, record_id, s.1 AS memory_id, s.2 AS record_json,
           s.3 AS status, s.4 AS valid_at, s.5 AS valid_to, s.6 AS tombstoned_at,
           s.7 AS created_at, s.8 AS version, s.9 AS user_id,
           s.10 AS source_class, s.11 AS identity_agent, s.12 AS session_id/*row_labels*/,
           latest_hash, first_version, next_version, retired_now
    FROM ({_AS_OF_SOURCE})"""

# The label condition applies to the row at the bound: a hidden one is absent.
_AT_K = f"""{_ROWS_AT_K}
    WHERE /*label*/"""

# The record that applied at the world time `as_of` in each line of records: among the
# records counted at the bound that had started by then, the one first written last. A
# line is a logical key, `/*line*/` adding any further column that splits it; a record
# with no key is its own logical key. The label condition applies to that record, so a
# hidden one hides its line and never gives its place to the record it superseded.
_LATEST_IN_LINE = f"""
    SELECT * FROM (
        SELECT * FROM ({_ROWS_AT_K}) AS a
        WHERE coalesce(a.valid_at, a.created_at) <= {{as_of:DateTime}}
        ORDER BY a.first_version DESC, a.record_id DESC
        LIMIT 1 BY a.namespace, a.memory_key,/*line*/
                   if(a.memory_key = '', a.record_id,
                      toUUID('00000000-0000-0000-0000-000000000000'))
    )
    WHERE /*label*/"""

# One record a logical key.
_DECIDERS = _LATEST_IN_LINE.replace("/*line*/", "")

# A requirement, hypothesis or experiment record is its writer's own: a write supersedes
# only its writer's records of the key (`records._own`), so each writer's records of a key
# are a line of their own, and the query with no time field serves each line's live record
# (`_matching_records`). So a hidden record drops its writer's line alone, and another
# writer's record, hidden, deleted or later, never takes a line's place.
_WRITER_DECIDERS = _LATEST_IN_LINE.replace(
    "/*line*/", " a.identity_agent, a.user_id, a.session_id,"
)

# A decision's versions tile by said time (`decision_current`), and one said before the
# current version is written after it: the record that applied at `as_of` is the one whose
# interval holds it, among the key's active or superseded records at the bound, the one
# that started latest, then first written last. A decision's key is one line whatever its
# writer, since a decision write supersedes every writer's record of the key. A
# requirement, hypothesis or experiment takes `_WRITER_DECIDERS`, every other schema
# `_DECIDERS`.
_DECIDERS_BY_INTERVAL = f"""
    SELECT * FROM (
        SELECT * FROM ({_ROWS_AT_K}) AS a
        WHERE coalesce(a.valid_at, a.created_at) <= {{as_of:DateTime}}
          AND a.status IN ('active', 'superseded') AND a.tombstoned_at IS NULL
          AND {record_holds_sql("{as_of:DateTime}", "a")}
        ORDER BY coalesce(a.valid_at, a.created_at) DESC, a.first_version DESC,
                 a.record_id DESC
        LIMIT 1 BY a.namespace, a.memory_key, if(a.memory_key = '', a.record_id,
                                                 toUUID('00000000-0000-0000-0000-000000000000'))
    )
    WHERE /*label*/"""

# The record time the bound `k` stands for.
_K_TIME = "fromUnixTimestamp64Nano(toInt64({k:UInt64}))"
# The decider is served while it holds: a `rejected` or tombstoned one serves nothing,
# and its end is half-open.
_SERVED_AS_OF = (
    "r.status IN ('active', 'superseded') AND r.tombstoned_at IS NULL "
    f"AND {record_holds_sql('{as_of:DateTime}', 'r')}"
)

# The records whose field rows pass every term. A record's field rows are written with it
# and again by each rewrite in place (`records.restamp_records`), and FINAL serves the
# latest, which hold the served row's values while its JSON is the record's latest. A
# record whose JSON a rewrite changed after the bound is judged by the JSON it served
# (`_json_terms`): the field rows it had then are gone.
_FIELDS_PASS = """r.record_id IN (
        SELECT f.record_id FROM loom.memory_record_fields AS f FINAL
        WHERE f.org = {org:String} AND /*key:f*/
          AND f.schema_name = {schema:String}
        GROUP BY f.record_id
        HAVING """


def _build_record_query_at(
    input: Any,
    record_ns: int,
    world: datetime | None,
    label: label_scope.LabelScope,
    fenced_users: Sequence[str] = (),
    *,
    fenced_extractor: bool = False,
) -> tuple[str, dict[str, Any]]:
    """(sql, params) for memory.record.query at the record bound `record_ns`, read from
    the records' version history. With no `world` a record is served when its state at
    the bound is what the query with no time field serves; with one, the record that
    applied at that world time: a decision's one a key by its interval
    (`_DECIDERS_BY_INTERVAL`), a requirement's, hypothesis's or experiment's one a key and
    writer (`_WRITER_DECIDERS`), any other's one a key (`_DECIDERS`). Each row carries the
    version row chosen, its writer, by which the erasure fence drops it
    (`past_time_records._withheld`), whether a later version exists (`since`,
    `next_version`), and under `world` where its start came from (`valid_basis`). Pure,
    with every value bound, as `_build_record_query` is. `label` is the request's label
    scope of the namespace: a record whose row at the bound it leaves out is not served.
    While its condition reads a label column (`LabelScope.reads_labels`: it leaves out a
    removal, or reads label sets of a derived shadow), a record is served only when it is
    one the request reads now (`_read_now`), as the query with no time field and the head
    check after it judge a record, before the LIMIT, so the page is that of a namespace
    that never held a record the request may not read. Under any scope the record of a
    memory whose row is `high` in any version is left out too, by the row chosen
    (`_not_high`), so the statement runs with `_WRITER_SETTINGS` and a caller sends it as
    a decision statement. The records of `fenced_users`, the users an erasure's fence
    holds, lowercased, and with `fenced_extractor` the decision extractor's are left out
    before the `LIMIT` (`_unfenced`), by the row chosen, so a page holds the records the
    fence keeps; as the label condition, a record left out about a world time gives its
    line to no other."""
    params: dict[str, Any] = {
        "org": input.org,
        "schema": input.schema_name,
        "lim": input.limit + 1,
        "k": int(record_ns),
    }
    if world is None:
        source, basis = _AT_K, "CAST(NULL AS Nullable(String))"
        served = _served_at(input.schema_name, _K_TIME)
    else:
        if input.schema_name == decision_schema.SCHEMA_NAME:
            source = _DECIDERS_BY_INTERVAL
        elif input.schema_name in NON_DECISION_KINDS:
            source = _WRITER_DECIDERS
        else:
            source = _DECIDERS
        served = _SERVED_AS_OF
        basis = "if(r.valid_at IS NULL, 'first_write', 'stated')"
        params["as_of"] = world
    source = source.replace("/*row_labels*/", _ROW_LABELS if label.reads_labels else "")
    terms = _predicate_terms(input, params)
    fields = ""
    if terms:
        rows = f"{_FIELDS_PASS}{' AND '.join(_row_terms(terms))})"
        held = " AND ".join(_json_terms(terms, "r.record_json"))
        fields = f" AND if(cityHash64(r.record_json) = r.latest_hash, {rows}, {held})"
    if label.reads_labels:
        fields += _read_now(label, input.namespace, params, of="r.", schema_name=input.schema_name)
    fields += _not_high(input.namespace, params, alias="r")
    sql = (
        "SELECT toString(r.record_id) AS rid, r.memory_key AS memory_key, "
        "ifNull(toString(r.memory_id), '') AS mid, r.record_json AS record_json, "
        "r.status AS status, r.valid_at AS valid_at, r.valid_to AS valid_to, "
        "r.version AS version, r.next_version AS next_version, "
        "r.retired_now AS retired_now, r.user_id AS user_id, r.source_class AS source_class, "
        "r.identity_agent AS identity_agent, r.session_id AS session_id, "
        "multiIf(r.next_version = 0, 'current', r.retired_now, 'deleted', 'changed') AS since, "
        f"{basis} AS valid_basis "
        f"FROM ({source}) AS r "
        f"WHERE {served}{fields}{_unfenced(fenced_users, params, extractor=fenced_extractor)} "
        "ORDER BY r.version DESC, r.record_id "
        "LIMIT {lim:UInt32}"
    )
    return label_scope.fill(sql + _WRITER_SETTINGS, label, params), params


# The term that leaves out of a read of records each active record the request may not read
# by its writer's memory row at the key, as `hidden_records` judges it: a record carries the
# removals that row had when it was written, so it lacks one the row took since, and none of
# it is served. memory.record.query's page leaves the record out, before its LIMIT
# (`_build_record_query`, and at a past time `_read_now` through `_read_records`); where a
# record history starts, none of that record's versions counts (`_read_now` in
# `record_history_start`, through `_read_records`); in the record conflicts, no conflict row
# that quotes it is served (`record_conflicts`). The term tests the record id of the read's
# own rows (`/*of*/`, '' or their alias with its dot). At run time it reads the records
# `hidden_records` judges (`_judged_records`), of the schema and key a statement asks where
# it names them (`/*r_keys*/`, `/*w_keys*/`, `_record_keys`), into a set of their writers;
# reads `loom.memory` under FINAL in the namespace itself and none of its shadows
# (`/*writers*/`), where each writer's row at the key is, keeping each row in that set whose
# newest version, deleted or not, carries a removal the request does not hold
# (`/*removals*/`, `label_scope.removals_and`); and reads the judged records again for the
# ids of those the kept rows wrote. So it reads the namespace's memory rows at most, and
# every set it builds is bound by the namespace's judged records, or by those of the key
# asked.
_HIDDEN_BY_WRITER = f"""
  AND /*of*/record_id NOT IN (
    SELECT r.record_id FROM loom.memory_records AS r FINAL
    WHERE {_judged_records("r.")}/*r_keys*/
      AND (r.namespace, r.identity_agent, r.user_id, r.session_id, r.memory_key) IN (
        SELECT namespace, agent, user_id, session_id, memory_key FROM loom.memory FINAL
        WHERE org = {{org:String}} AND /*writers*/
          AND (namespace, agent, user_id, session_id, memory_key) IN (
            SELECT w.namespace, w.identity_agent, w.user_id, w.session_id, w.memory_key
            FROM loom.memory_records AS w FINAL WHERE {_judged_records("w.")}/*w_keys*/)
          AND NOT (1/*removals*/)))"""


# The settings of a statement that judges the writers' rows, a record query's, a history
# start's, a record history's or the record conflicts': a decision statement's
# consistency, as `label_heads_by_identity_keys` reads those rows, and each set the
# statement hands the primary index kept from it past `sql.FINAL_INDEX_MAX_KEYS`, since
# each writer key's rows are read under FINAL. The setting caps each set of the statement
# alike: the writer keys of the judged records, one a record (50 agents with 20 keys each
# make 1,000), the writers' rows among them that carry a removal, the ids of the records
# those rows wrote, in the record conflicts, a record query at a past time and where its
# record history starts, the ids of the records the request reads, and the writers a
# statement asks the `high` versions of (`_not_high`).
_WRITER_SETTINGS = (
    f"\n{_SEQUENTIAL}, use_index_for_in_with_subqueries_max_values = {FINAL_INDEX_MAX_KEYS}"
)


def _record_keys(
    params: dict[str, Any], schema_name: str = "", memory_key: str = "", alias: str = ""
) -> str:
    """The terms that bound a read of records, or of their conflict rows, over `alias` (''
    or a table alias with its dot) to `schema_name` and `memory_key` where they are given,
    each as an `AND …` clause, their values bound in `params`."""
    terms = ""
    if schema_name:
        params["schema"] = schema_name
        terms += f" AND {alias}schema_name = {{schema:String}}"
    if memory_key:
        params["key"] = memory_key
        terms += f" AND {alias}memory_key = {{key:String}}"
    return terms


def _not_high(namespace: str, params: dict[str, Any], *, alias: str = "", writers: str = "") -> str:
    """The `AND …` term that leaves out of a read's rows (records or their versions, under
    the table alias `alias`, '' for none) each one of a memory whose row is `high` in any
    version (`record_writers.writer_high`), its names bound in `params`: the statements of
    memory.record.query, memory.record.history and memory.record.conflicts take it,
    under any label scope, before their LIMIT. `writers` is a subquery of the writers
    and keys the statement asks of, where it names a key or the records; with none,
    the namespace's `high` versions are read."""
    return f"\n  AND NOT {writer_high(namespace, params, alias=alias, writers=writers)}"


# The writer and key of each record at the schema and key a statement names
# (`/*keys*/`, `_record_keys`), or of each version of the records it names: what
# `_not_high` asks the `high` versions of, so they are read by the sort key. A record's
# writer and key are the same in every version, so neither read takes FINAL.
_WRITERS_AT_KEY = (
    "SELECT identity_agent, user_id, session_id, memory_key FROM loom.memory_records "
    "WHERE org = {org:String} AND namespace IN {high_names:Array(String)}/*keys*/"
)
_WRITERS_OF_IDS = (
    "SELECT identity_agent, user_id, session_id, memory_key FROM loom.memory_record_versions "
    "WHERE org = {org:String} AND namespace IN {high_names:Array(String)} "
    "AND record_id IN {ids:Array(UUID)}"
)


def not_high_versions(namespace: str, params: dict[str, Any]) -> tuple[str, str]:
    """`_not_high` over the versions of the records `{ids}` names, which a record history
    reads, and the settings its statement then ends with (`_WRITER_SETTINGS`): the `high`
    versions are asked of those records' writers alone."""
    return _not_high(namespace, params, writers=_WRITERS_OF_IDS), _WRITER_SETTINGS


# The ids of a namespace's records of a memory whose row is `high` in any version, of the
# schema and key a statement names (`/*keys*/`): no conflict row that quotes one is served
# (`record_conflicts`). A record's id, writer and key are the same in every version, so no
# FINAL.
_HIGH_RECORDS = (
    "SELECT record_id FROM loom.memory_records "
    "WHERE org = {org:String} AND namespace IN {high_names:Array(String)}/*keys*/ AND /*high*/"
)


def _high_records(
    namespace: str, params: dict[str, Any], *, schema_name: str = "", memory_key: str = ""
) -> str:
    """`_HIGH_RECORDS` of `namespace`, of `schema_name` and `memory_key` where they are
    given, its values bound in `params`. With a key the `high` versions are asked of the
    writers of the records at it (`_WRITERS_AT_KEY`), a read by the versions' sort key;
    with none, of the namespace."""
    keys = _record_keys(params, schema_name, memory_key)
    writers = _WRITERS_AT_KEY.replace("/*keys*/", keys) if memory_key else ""
    high = writer_high(namespace, params, writers=writers)
    return _HIGH_RECORDS.replace("/*keys*/", keys).replace("/*high*/", high)


async def served_by_authority[Row: Mapping[str, Any]](
    org: str, namespace: str, rows: list[Row], *, key: str = "memory_key"
) -> list[Row]:
    """`rows`, each a record's with its writer (`identity_agent`, `user_id`, `session_id`)
    and its memory key under `key`, less under the Postgres authority those of a record
    whose writer's memory head at the key is `high` there (`pg_records.high_writers`). A
    record read's statement tests the versions ClickHouse holds (`_not_high`), which
    under that authority trail the row's commits, and no read waits at the delivery
    barrier for them. So a read whose statement serves the records (a record query at a
    past time, a record history, the search records leg, and the record conflicts through
    `quoting_served`) tests the head after it: one statement for the rows its own
    answered, none when it answered no row. A row it drops is in no count of what the
    read served, and the read's `truncated` says what its statement answered. Under
    ClickHouse the statement tested every version."""
    if not pg.enabled() or not rows:
        return rows
    high = await pg_records.high_writers(org, namespace, {str(r[key]) for r in rows})
    written = ("identity_agent", "user_id", "session_id", key)
    return [r for r in rows if tuple(str(r[c]) for c in written) not in high]


def _hidden_by_writer(
    label: label_scope.LabelScope,
    namespace: str,
    params: dict[str, Any],
    *,
    schema_name: str = "",
    memory_key: str = "",
    of: str = "",
) -> str:
    """`_HIDDEN_BY_WRITER` under `label`, over the records of `schema_name` and `memory_key`
    where they are given, its values bound in `params`, testing the record id of the
    read's rows under the alias `of` ('' or an alias with its dot): a writer's row at a
    record's key is in the record's namespace, never a shadow. Its `/*label:*/` places are
    left for `label_scope.fill`."""
    names = label_scope.key_sql(
        label_scope.without_shadows(label), params, prefix="hw", table="loom.memory"
    )
    removals = label_scope.removals_and(label, namespace, params, prefix="hw")
    return (
        _HIDDEN_BY_WRITER.replace("/*of*/", of)
        .replace("/*writers*/", names)
        .replace("/*removals*/", removals)
        .replace("/*r_keys*/", _record_keys(params, schema_name, memory_key, "r."))
        .replace("/*w_keys*/", _record_keys(params, schema_name, memory_key, "w."))
    )


# The ids of the namespace's records whose own row the request's label condition admits
# (`/*label*/`), after FINAL where it reads a label column (`/*final*/`): `_read_records`
# limits them to a schema and key and leaves out those of the writers an erasure's fence
# holds and those the request may not read by their writers' rows. A condition that reads
# no label column needs no FINAL: a record's id, namespace and writer are the same in
# every version.
_READ_RECORDS = (
    "SELECT record_id FROM loom.memory_records/*final*/ WHERE org = {org:String} AND /*label*/"
)


def _read_records(
    label: label_scope.LabelScope,
    namespace: str,
    params: dict[str, Any],
    *,
    schema_name: str = "",
    memory_key: str = "",
    fenced_users: Sequence[str] = (),
    fenced_extractor: bool = False,
) -> str:
    """A subquery of the ids of `namespace`'s records the request reads under `label`, of
    `schema_name` and `memory_key` where they are given, its values bound in `params`: each
    record whose own current row the condition admits, after FINAL where it reads a label
    column, less the records of `fenced_users`, the users an erasure's fence holds,
    lowercased, and with `fenced_extractor` the decision extractor's (`_unfenced`), and,
    while it leaves out a removal of the namespace, each active record whose writer's
    memory row at the key the request may not read (`_hidden_by_writer`), as
    memory.record.history leaves them out (`hidden_records`). A conflict row quotes only
    these (`record_conflicts`); under a scope that leaves out rows of the namespace, a
    record query at a past time serves only these, and where its record history starts
    counts only their versions (`_read_now`), whose own rows the fence terms judge. Its
    `/*label*/` places are left for `label_scope.fill`."""
    final = " FINAL" if label.reads_labels else ""
    read = _READ_RECORDS.replace("/*final*/", final)
    read += _record_keys(params, schema_name, memory_key)
    read += _unfenced(fenced_users, params, extractor=fenced_extractor)
    if judges_writers(label, namespace):
        read += _hidden_by_writer(
            label, namespace, params, schema_name=schema_name, memory_key=memory_key
        )
    return read


def _read_now(
    label: label_scope.LabelScope,
    namespace: str,
    params: dict[str, Any],
    *,
    of: str = "",
    schema_name: str = "",
) -> str:
    """The `AND …` term that keeps of a read's rows (`of`, '' or their alias with its dot)
    those of the records the request reads now under `label`, of `schema_name` where it is
    given, its values bound in `params`. A scope that leaves out rows of the namespace
    (`LabelScope.narrows`) tests each row's record id against those records'
    (`_read_records`). Any other scope admits every row of the namespace itself and leaves
    out only rows of its derived shadow, so a row of the namespace passes by its name (the
    condition over the targets alone, `without_shadows`) and a row of the shadow by the ids
    of the shadow's records whose current row the scope admits (`namespaces_sql` over the
    shadow alone): that set is bound by the shadow's records, not the namespace's. Its
    `/*label*/` places are left for `label_scope.fill`."""
    if label.narrows:
        read = _read_records(label, namespace, params, schema_name=schema_name)
        return f" AND {of}record_id IN ({read})"
    own = label_scope.namespaces_sql(
        label_scope.without_shadows(label), params, alias=of.rstrip("."), prefix="rt"
    )
    shadow = label_scope.namespaces_sql(label, params, prefix="rn", shadows_only=True)
    keys = _record_keys(params, schema_name)
    return (
        f" AND ({own} OR {of}record_id IN ("
        f"SELECT record_id FROM loom.memory_records FINAL WHERE org = {{org:String}} "
        f"AND {shadow}{keys}))"
    )


def judges_writers(label: label_scope.LabelScope, namespace: str) -> bool:
    """Whether memory.record.query's statement, `record_history_start` and
    `record_conflicts` under `label` judge records by the label of their writers' rows in
    `loom.memory` (`_HIDDEN_BY_WRITER`): while it leaves out a removal of `namespace`'s.
    Each statement and the barrier a caller waits at before it ask it. Each judges the
    writers' rows for a `high` version under any scope (`_not_high`), which adds no wait."""
    return bool(label_scope.removals_and(label, namespace, {}))


def _unfenced(
    fenced_users: Sequence[str], params: dict[str, Any], *, extractor: bool = False
) -> str:
    """The term that leaves out of a read of records, or of their versions, the rows an
    erasure's fence holds, by the rule a memory key is dropped by
    (`past_time.Fence.drops_writer`): those of `fenced_users`, the users the fence
    holds, lowercased (`sql.unfenced_user_sql`), and with `extractor` those the decision
    extractor wrote, which a speaker erasure's fence holds (`sql.unfenced_extractor_sql`).
    Its values are bound in `params`; empty for no user and no extractor, which binds
    nothing."""
    term = ""
    if fenced_users:
        params["users"] = list(fenced_users)
        term += f" AND {unfenced_user_sql('users')}"
    if extractor:
        term += f" AND {unfenced_extractor_sql('identity_agent', params)}"
    return term


async def record_history_start(
    org: str,
    namespace: str,
    label: label_scope.LabelScope,
    fenced_users: Sequence[str] = (),
    *,
    ch: _CHClient | None = None,
) -> int:
    """The oldest version stamp of the namespace's record history that the request may be
    served under `label`, its label scope of the namespace; 0 when there is none. A
    condition that reads a label column applies to each version after `FINAL`, as the
    history reads take it, and counts only the versions of records the request reads now
    (`_read_now`), as a record query at a past time serves no other, leaving out a record
    whose current row the scope leaves out and, while the scope leaves out a removal, an
    active record whose writer's memory row carries one (`_HIDDEN_BY_WRITER`). The plain
    filter names the namespace alone, which every copy of a version shares, and merges
    nothing. Under any scope no version of the record of a memory whose row is `high` in
    any version counts (`_not_high`). The statement judges the writers' rows as a decision
    statement at sequential consistency, by the copy of them ClickHouse holds. Under the
    Postgres authority that copy trails the rows' commits, so a caller whose scope leaves
    out a removal first waits until ClickHouse holds every memory row the namespace
    committed (`judges_writers` says when). Then no version the request may not read says
    where the history it is served starts. It reads the namespace's whole range of the
    history, so a caller reads it only when its answer is needed. `fenced_users` are the
    users an erasure's fence holds, lowercased: their records are left out, as the read
    drops them (`_unfenced`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    terms = _unfenced(fenced_users, params)
    if label.reads_labels:
        terms += _read_now(label, namespace, params)
    terms += _not_high(namespace, params)
    final = " FINAL" if label.reads_labels else ""
    sql = (
        f"SELECT min(version) AS oldest FROM loom.memory_record_versions{final} "
        f"WHERE org = {{org:String}} AND /*label*/{terms}{_WRITER_SETTINGS}"
    )
    # The places left are the record tables', which name no writer column.
    sql = label_scope.fill(sql, label, params, table="loom.memory_record_versions")
    with decision_reads():
        row = await ch.query_one(sql, params)
    return int(row["oldest"]) if row else 0


async def record_heads(
    org: str,
    namespace: str,
    schema_name: str,
    records: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> dict[str, bool]:
    """The current row of each of `records`, a `(memory_key, record_id)` each, by record
    id: whether it is tombstoned. A record with no current row is absent. The pairs
    complete the table's sort key, so the read is a keyed one. A current row the
    request's label scope leaves out reads as absent."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "schema": schema_name, "pairs": list(records)}
    names = await label_scope.where(params, org=org, targets=[namespace])
    rows = await ch.query_all(
        "SELECT toString(record_id) AS rid, tombstoned_at IS NOT NULL AS retired "
        f"FROM loom.memory_records FINAL WHERE org = {{org:String}} AND {names} "
        "AND schema_name = {schema:String} "
        "AND (memory_key, record_id) IN {pairs:Array(Tuple(String, UUID))}",
        params,
    )
    return {str(r["rid"]): bool(r["retired"]) for r in rows}


# The writer and key of each of some records the request reads that is its key's active
# record, which `hidden_records` judges by its writer's memory row there. `/*label*/` is
# the request's label condition (`label_scope.fill`), taken after FINAL; `/*records*/`
# names the records by as much of the sort key as the caller knows.
_ACTIVE_WRITERS = f"""
SELECT toString(record_id) AS rid, org, namespace, identity_agent AS agent, user_id,
       session_id, memory_key
FROM loom.memory_records FINAL
WHERE {_judged_records()} AND /*records*/"""


async def hidden_records(
    org: str,
    namespace: str,
    record_ids: Sequence[str],
    *,
    schema_name: str = "",
    memory_keys: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> set[str]:
    """The ids of `record_ids`, as the caller spelled them, of the records the request
    may not read by their writer's memory row at the key, which memory.record.history
    serves no version of, and memory.record.query's statement leaves out in SQL
    (`_HIDDEN_BY_WRITER`): a record stores the removals that row
    carried when it was written, so it lacks one the row took since. Under Postgres, a
    record whose head stands is judged so (`pg_records.hidden_heads`). Under ClickHouse,
    an active record the request reads is judged (`label_scope.admits`) by that row's
    newest version, deleted or not, which a record write reads its removals from
    (`label_heads_by_identity_keys`); a record with no key, or whose writer has no row
    there, by its own label alone. A caller that knows the records' schema, and their
    keys, passes them so the read is a keyed one. Nothing is read when the scope leaves
    out no row of the namespace. Whether a version of that row is `high` is not asked
    here: a read that leaves such a record out tests it in its own statement
    (`_not_high`)."""
    if pg.enabled():
        return await pg_records.hidden_heads(org, namespace, record_ids)
    if not record_ids:
        return set()
    label = await label_scope.scope(org, [namespace])
    if not label.narrows:
        return set()
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ids": list(record_ids)}
    records: list[str] = []
    if schema_name:
        params["schema"] = schema_name
        records.append("schema_name = {schema:String}")
    if memory_keys:
        params["memory_keys"] = list(memory_keys)
        records.append("memory_key IN {memory_keys:Array(String)}")
    records.append("record_id IN {ids:Array(UUID)}")
    sql = _ACTIVE_WRITERS.replace("/*records*/", " AND ".join(records))
    with decision_reads():
        rows = await ch.query_all(label_scope.fill(sql, label, params), params)
    writers = {UUID(str(r["rid"])): identity_key(r) for r in rows}
    heads = await label_heads_by_identity_keys(
        sorted(set(writers.values())), include_tombstoned=True, ch=ch
    )
    hidden = {
        rid
        for rid, writer in writers.items()
        if writer in heads and not label_scope.admits(heads[writer], label)
    }
    return {v for v in record_ids if as_uuid(v) in hidden}


# A namespace's conflict rows, newest first: `/*filters*/` adds those of the request.
_CONFLICTS = """
SELECT schema_name, memory_key, field_name, prior_value, incoming_value,
       toString(prior_record_id) AS prid, toString(incoming_record_id) AS irid,
       toString(prior_memory_id) AS pmid, toString(incoming_memory_id) AS imid,
       detected_at, resolved_at, source_class
FROM loom.memory_record_conflicts FINAL
WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL/*filters*/
ORDER BY detected_at DESC, schema_name, memory_key, field_name
LIMIT {limit:UInt32}"""


# The writer and key of each record a page of conflict rows quotes, named by its schema,
# key and id, which complete the records' sort key under the namespace's two names. A
# record's writer and key are the same in every version, so no FINAL.
_QUOTED_WRITERS = f"""
SELECT DISTINCT toString(record_id) AS rid, identity_agent, user_id, session_id, memory_key
FROM loom.memory_records
WHERE org = {{org:String}} AND namespace IN {{high_names:Array(String)}}
  AND (schema_name, memory_key, record_id) IN {{quoted:Array(Tuple(String, String, UUID))}}
{_SEQUENTIAL}"""


async def quoting_served(
    org: str, namespace: str, rows: list[dict[str, Any]], ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """`rows`, a page of the conflict rows `record_conflicts` answers, less under the
    Postgres authority each that quotes a record whose writer's memory head at the key is
    `high` there. A conflict row names its two records and not their writers, so those
    are read first (`_QUOTED_WRITERS`, a decision statement sent for every page that
    holds a row) and judged as a read's own rows are (`served_by_authority`). A row it
    drops is counted nowhere: the page is short, and whether more rows follow is what
    the statement answered."""
    if not pg.enabled() or not rows:
        return rows
    ch = ch or _default_client()
    quoted = {
        (str(r["schema_name"]), str(r["memory_key"]), str(r[rid]))
        for r in rows
        for rid in ("prid", "irid")
    }
    params = {"org": org, "high_names": key_names(namespace), "quoted": sorted(quoted)}
    with decision_reads():
        writers = await query_all_sliced(ch, _QUOTED_WRITERS, params, "quoted")
    served = {str(w["rid"]) for w in await served_by_authority(org, namespace, writers)}
    hidden = {str(w["rid"]) for w in writers} - served
    return [r for r in rows if r["prid"] not in hidden and r["irid"] not in hidden]


async def record_conflicts(
    input: Any,
    label: label_scope.LabelScope,
    fenced_users: Sequence[str] = (),
    *,
    fenced_extractor: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The conflict rows of memory.record.conflicts, `input.limit` + 1 at most, under
    `label`, the request's label scope of `input.namespace`. A conflict row carries no
    label columns and quotes the values of the two records its fold compared, so while the
    scope leaves out rows of the namespace (`LabelScope.narrows`), while `fenced_users`,
    the users an erasure's fence holds, lowercased, name any, or with `fenced_extractor`,
    which a person erasure's fence sets for the decision extractor's records, a row is
    taken only when both are records the request reads (`_read_records`), every read of
    records limited by the request's schema and key filters. Under any scope no row is
    taken that quotes the record of a memory whose row is `high` in any version
    (`_high_records`), as its prior or as its incoming record. The judgement runs before
    the LIMIT, so the page and whether more follow are those of a namespace that never
    held a record the request may not read. It reads the writers' rows as
    `record_history_start` does: a decision statement at sequential consistency, by the
    copy of those rows ClickHouse holds, which under the Postgres authority a caller whose
    scope leaves out a removal first waits for (`judges_writers`). Under that authority
    a caller then has the page it serves judged by the memory heads there of its
    records' writers (`quoting_served`)."""
    params: dict[str, Any] = {"org": input.org, "ns": input.namespace, "limit": input.limit + 1}
    keyed = _record_keys(params, input.schema_name, input.memory_key)
    terms = keyed + (" AND resolved_at IS NULL" if input.open_only else "")
    high = _high_records(
        input.namespace, params, schema_name=input.schema_name, memory_key=input.memory_key
    )
    terms += f" AND incoming_record_id NOT IN ({high}) AND prior_record_id NOT IN ({high})"
    if label.narrows or fenced_users or fenced_extractor:
        quoted = _read_records(
            label,
            input.namespace,
            params,
            schema_name=input.schema_name,
            memory_key=input.memory_key,
            fenced_users=fenced_users,
            fenced_extractor=fenced_extractor,
        )
        terms += f" AND incoming_record_id IN ({quoted}) AND prior_record_id IN ({quoted})"
    sql = _CONFLICTS.replace("/*filters*/", terms) + _WRITER_SETTINGS
    sql = label_scope.fill(sql, label, params, table="loom.memory_records")
    with decision_reads():
        return await (ch or _default_client()).query_all(sql, params)


async def audience_cost(
    input: Any, label: label_scope.LabelScope, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The records a read of memory.record.query for an audience left out
    (`build_audience_cost`), under the request's label scope of the namespace, `label`."""
    sql, params = build_audience_cost(input, label)
    # the caller's filters shape the statement: the caller-shaped ceilings apply
    with caller_shaped(), decision_reads():
        return await (ch or _default_client()).query_all(sql, params)


async def history_audience_cost(
    org: str,
    namespace: str,
    record_id: str,
    label: label_scope.LabelScope,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The versions of `record_id` a read of its history for an audience left out, each
    its version and writer (`identity_agent`, `user_id`, `session_id`), among those
    memory.record.history serves (`SERVED_VERSIONS`): those of the label sets the
    request's caller reads and its audience does not (`label_scope.withheld_scope`), and
    those written for one user under `label`, the request's label scope of the record's
    `namespace`. None of the record of a memory whose row is `high` in any version, as the
    history serves none (`not_high_versions`)."""
    params: dict[str, Any] = {"org": org, "ids": [record_id]}
    served = label_scope.namespaces_sql(label, params)
    held = label_scope.namespaces_sql(label_scope.withheld_scope(label), params, prefix="lw")
    not_high, settings = not_high_versions(namespace, params)
    with decision_reads():
        return await (ch or _default_client()).query_all(
            "SELECT toString(version) AS version, identity_agent, user_id, session_id "
            "FROM loom.memory_record_versions FINAL "
            f"WHERE org = {{org:String}} AND ({held} OR ({served} AND user_id != '-')) "
            f"AND record_id IN {{ids:Array(UUID)}} AND {SERVED_VERSIONS}{not_high}{settings}",
            params,
        )


async def active_record_tally(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> tuple[int, datetime | None]:
    """Active records of the namespace under the request's label scope (a rewritten
    record's earlier version is a `superseded` row), and the newest write among them. The
    count scans the namespace by its names, so it holds the request's store figures back
    by its scope (`request_work.decided_scope`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    label = await request_work.decided_scope(org, [namespace])
    names = label_scope.namespaces_sql(label, params)
    row = await ch.query_one(
        "SELECT count() AS n, if(n = 0, NULL, max(updated_at)) AS latest "
        f"FROM loom.memory_records FINAL WHERE org = {{org:String}} AND {names} "
        f"AND {_live_record()}",
        params,
    )
    return (int(row["n"]), row["latest"]) if row else (0, None)


async def shared_record_count(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """How many active records the namespace holds written for no one user (`user_id` is
    '-'). The count scans the namespace by name, so it holds the request's store figures
    back where the org may hold a labelled row (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.memory_records FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        f"AND {_live_record()} AND user_id = '-'",
        {"org": org, "ns": namespace},
    )
    return int((row or {}).get("n") or 0)


async def record_field_states(
    org: str,
    namespace: str,
    schema_name: str,
    record_ids: list[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, str]]:
    """The state of each field of each of `record_ids`, records of `schema_name`, by
    record id then field name. The records were served under the request's label scope,
    so their field rows are read by the namespace's names alone."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "schema": schema_name, "ids": record_ids}
    label = await label_scope.scope(org, [namespace])
    rows = await ch.query_all(
        "SELECT toString(record_id) AS rid, field_name, value_state "
        "FROM loom.memory_record_fields FINAL "
        f"WHERE org = {{org:String}} AND {label_scope.key_sql(label, params)} "
        "AND schema_name = {schema:String} "
        "AND record_id IN {ids:Array(UUID)} AND tombstoned_at IS NULL",
        params,
    )
    states: dict[str, dict[str, str]] = {}
    for row in rows:
        states.setdefault(str(row["rid"]), {})[str(row["field_name"])] = str(row["value_state"])
    return states
