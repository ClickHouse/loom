"""The restrictive record of a governed write, made again after a restore (`loom reconcile`,
`server/cli/journal_replay.py`).

A governed write's restrictive record names each row it changed by the table's key and
holds each restrictive field's committed value (`governance_fields.classify`). The replay
reads the restored row of each key and plans one new version of it carrying those values.
It writes that version only when the restored row was written before the record was
committed and does not hold the values already: a row written at or after the commit holds
a later change, a reversal inside the backup among them, which a replay must not undo. A
version kept in whole seconds (`loom.namespaces.updated_at`, `loom.blacklist.created_at`)
reads as the start of its second, so a change made later within the record's own second
reads as written before it, and the tie goes to the restriction. The version it writes
sorts above the restored row and at the record's commit time, so a change the deployment
makes after the restore sorts above it.

Every entry a run plans for one key is planned over the row the run planned before it
(`own`), so the pages of one change, in one record or in several, land as one row, and a
later record of the same key sorts above it.

A ClickHouse head takes the row as an insert. A Postgres head under the Postgres authority
takes the changed columns as an update guarded by the version, when the head has the
ClickHouse table's key and columns (`TABLE_KEYS` `in_postgres`) and its version column; a
head keyed apart, or one with no version to guard by, is not written here
(`pg_unwritable`).

What a record cannot carry back is answered `re-issue` with the reason: a value recorded by
its digest, a row created with its key alone, a row deleted whole, or a runtime override
the restored store lacks or holds cleared (its default is wider than the limit the record
set). The operator makes those changes again before serving. Core: nothing here imports a
plane.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from server.core import governance_journal, pg
from server.core.ch import decision_reads, query_tag, quorum_writes
from server.core.datetimes import as_aware_utc, parse_iso_aware
from server.core.governance_fields import (
    GOVERNED_FIELDS,
    OVERRIDE_LIMITS,
    TABLE_KEYS,
    FieldRule,
    canon,
    decoded,
    members,
    rows_by_key,
)

Outcome = Literal["apply", "held", "re-issue"]

# The version column of each governance table whose `ReplacingMergeTree` is not versioned
# by `version` (tests/unit/test_journal_replay.py ties the list to `schemas/schema.sql`).
VERSION_COLUMNS: Final[Mapping[str, str]] = {
    "loom.namespaces": "updated_at",
    "loom.blacklist": "created_at",
}
# A UInt64 version is a time since the epoch, its unit read from its magnitude: (the least
# value in the unit, its ticks per second). Below the last, a counter: no time.
_SCALES: Final = ((10**17, 10**9), (10**14, 10**6), (10**11, 10**3), (10**8, 1))
# What a new row's UInt64 version counts, with no restored row to show the table's unit:
# nanoseconds, as every table whose row records carry the row draws it
# (tests/unit/test_journal_replay.py ties them).
_NEW_ROW_TICKS: Final = 10**9
_WRAPPER: Final = re.compile(r"^(?:Nullable|LowCardinality)\((.*)\)$")
_TYPE: Final = re.compile(r"^(\w+)(?:\((.*)\))?$")

# The Postgres heads with the ClickHouse table's key (`TABLE_KEYS` `in_postgres`) that hold
# no version column: each is rewritten in place by its own path, so an update of it has no
# version to guard by (tests/unit/test_journal_replay.py ties the set to
# `schemas/pg_migrations`).
PG_UNVERSIONED: Final = frozenset(
    {"loom.namespace_invites", "loom.org_admins", "loom.service_accounts", "loom.sso_links"}
)

HELD_NO_ROW: Final = "no restored row: the change has nothing to narrow"
HELD_SAME: Final = "the restored row holds the change"
HELD_NEWER: Final = "the restored row was written at or after the change"
HELD_PRESENT: Final = "the restored table holds the row"
# A runtime override with no row is its default, which is wider than the limit the
# record set: the override is made again by hand, as a cleared one is.
NO_OVERRIDE: Final = "no restored override: the default it lowered is in force"
# Why a Postgres head takes no planned version (`pg_unwritable`).
PG_KEYED_APART: Final = (
    "its Postgres head is keyed apart from its record and written by its own path alone: "
    "make the change again"
)
PG_NO_VERSION: Final = (
    "its Postgres head holds no version to guard an update by and is written by its own "
    "path alone: make the change again"
)


class NotReplayable(ValueError):
    """What a record cannot carry back; the text says why."""


@dataclass(frozen=True)
class Planned:
    """One key's replay: what it does, why, the version row an apply writes, and the
    columns that version changes over the row it was planned on."""

    key: dict[str, Any]
    outcome: Outcome
    detail: str = ""
    row: dict[str, Any] | None = field(default=None, repr=False)
    sets: dict[str, Any] = field(default_factory=dict, repr=False)


def version_column(table: str) -> str:
    return VERSION_COLUMNS.get(table, "version")


def head_store(table: str) -> Literal["clickhouse", "postgres"]:
    """Where `table`'s head lives in this deployment."""
    if pg.enabled() and table in governance_journal.PG_GOVERNANCE_TABLES:
        return "postgres"
    return "clickhouse"


def pg_unwritable(table: str) -> str:
    """Why a planned version of `table` is not written to its Postgres head, or '': the
    head is keyed apart from the ClickHouse table (a revocation keyed by its kind, a
    directory row), or holds no version column to guard the update by. Either is written
    by its own path alone."""
    if not TABLE_KEYS[table].in_postgres:
        return PG_KEYED_APART
    return PG_NO_VERSION if table in PG_UNVERSIONED else ""


# -- versions -------------------------------------------------------------------------------


def written_at(version: Any) -> datetime | None:
    """When a version was drawn: a DateTime column's value, or a UInt64 of nanoseconds,
    microseconds, milliseconds or seconds since the epoch, read by its magnitude; None for
    a counter."""
    if isinstance(version, datetime):
        return as_aware_utc(version)
    value = int(version)
    for least, ticks in _SCALES:
        if value >= least:
            return datetime.fromtimestamp(value / ticks, UTC)
    return None


def version_at(head: Any, at: datetime, column_type: str) -> Any:
    """The version a replay writes over a row versioned `head`: the record's commit time
    `at` in the head's unit, and always above the head."""
    at = as_aware_utc(at)
    if isinstance(head, datetime):
        step = timedelta(milliseconds=1)
        if _base(column_type) == "DateTime":
            # Whole seconds: rounded up, so the version never equals the head's.
            step, at = timedelta(seconds=1), _ceil_second(at)
        out = max(as_aware_utc(head) + step, at)
        return out if head.tzinfo else out.replace(tzinfo=None)
    value = int(head)
    for least, ticks in _SCALES:
        if value >= least:
            return max(value + 1, math.ceil(at.timestamp() * ticks))
    return value + 1


def new_version(at: datetime, column_type: str) -> Any:
    """The version of a row a replay creates, at the record's commit time `at`: a time
    column's value (whole seconds rounded up for a `DateTime`), else nanoseconds."""
    at = as_aware_utc(at)
    base = _base(column_type)
    if base == "DateTime":
        return _ceil_second(at)
    if base == "DateTime64":
        return at
    return math.ceil(at.timestamp() * _NEW_ROW_TICKS)


def _ceil_second(at: datetime) -> datetime:
    whole = at.replace(microsecond=0)
    return whole if whole == at else whole + timedelta(seconds=1)


# -- column values --------------------------------------------------------------------------


def _unwrapped(column_type: str) -> str:
    while m := _WRAPPER.fullmatch(column_type):
        column_type = m[1]
    return column_type


def _base(column_type: str) -> str:
    m = _TYPE.fullmatch(_unwrapped(column_type))
    return m[1] if m else column_type


def _args(column_type: str) -> list[str]:
    """The type arguments of `Array(T)`, `Map(K, V)` or `Tuple(...)`, split at the top
    level."""
    m = _TYPE.fullmatch(_unwrapped(column_type))
    inner = (m[2] if m else "") or ""
    out, depth, start = [], 0, 0
    for i, c in enumerate(inner):
        depth += c == "("
        depth -= c == ")"
        if c == "," and depth == 0:
            out.append(inner[start:i].strip())
            start = i + 1
    return [*out, inner[start:].strip()] if inner else []


def nullable(column_type: str) -> bool:
    return column_type.startswith(("Nullable(", "LowCardinality(Nullable("))


def coerce(column_type: str, value: Any) -> Any:
    """`value`, as a record body holds it (`governance_fields.canon`: a time as ISO text, a
    UUID as text, a tuple as a list), in the form the column's native insert takes."""
    if value is None:
        if nullable(column_type):
            return None
        raise NotReplayable(f"the record holds no value for a {column_type} column")
    base = _base(column_type)
    if base in ("DateTime", "DateTime64", "Date", "Date32"):
        if isinstance(value, datetime):
            return as_aware_utc(value)
        at = parse_iso_aware(str(value).replace("Z", "+00:00"))
        if at is None:
            raise NotReplayable(f"the record holds no time for a {column_type} column")
        return at
    if base == "UUID":
        return uuid.UUID(str(value))
    if base == "Bool":
        return bool(value)
    if base.startswith(("UInt", "Int")):
        return int(value)
    if base.startswith(("Float", "Decimal")):
        return float(value)
    if base == "Array":
        (inner,) = _args(column_type)
        return [coerce(inner, v) for v in _listed(value, column_type)]
    if base == "Map":
        key_type, value_type = _args(column_type)
        if not isinstance(value, Mapping):
            raise NotReplayable(f"the record holds no map for a {column_type} column")
        return {coerce(key_type, k): coerce(value_type, v) for k, v in value.items()}
    if base == "Tuple":
        raise NotReplayable(f"a {column_type} value is not replayed from its record")
    return value if isinstance(value, str) else governance_journal.dumps(value)


def _listed(value: Any, column_type: str) -> list[Any]:
    if not isinstance(value, list | tuple):
        raise NotReplayable(f"the record holds no list for a {column_type} column")
    return list(value)


def _digested(value: Any) -> bool:
    """Whether a row record carries the value by its SHA-256 and length."""
    return isinstance(value, Mapping) and set(value) == {"sha256", "length"}


def _with_path(doc: Any, path: Sequence[str], value: Any) -> Any:
    """`doc` with the key `path` names set to `value`. A JSON text met on the way is
    decoded and written back as text, as `governance_fields` reads it."""
    if isinstance(doc, str | bytes):
        inner = decoded(doc) if doc else {}
        if not isinstance(inner, Mapping):
            raise NotReplayable("the restored JSON column holds no object at the field's path")
        return governance_journal.dumps(_with_path(inner, path, value))
    if doc is None:
        doc = {}
    if not isinstance(doc, Mapping):
        raise NotReplayable("the restored JSON column holds no object at the field's path")
    key, *rest = path
    return {**doc, key: _with_path(doc.get(key), rest, value) if rest else value}


# -- planning (pure) --------------------------------------------------------------------------


def _value(fragment: Mapping[str, Any]) -> Any:
    """A field's committed value in its fragment; NotReplayable when the record holds it by
    its digest."""
    if "new" not in fragment:
        raise NotReplayable("the record holds the value by its digest")
    return fragment["new"]


def _set_diff(rule: FieldRule, fragment: Mapping[str, Any], current: Any, kind: str) -> Any:
    """`current` with the restrictive side of a set difference applied: the members the
    record removed taken out, or those it added (a set whose added members restrict) put in."""
    side = "added" if rule.added_restricts else "removed"
    named = set(fragment.get(side) or ())
    if rule.items == "":
        items = list(current or ())
        if side == "removed":
            return [v for v in items if not members(rule, [v]) & named]
        if [_base(t) for t in _args(kind)] != ["String"]:
            raise NotReplayable("an added member of a structured set is not replayed")
        held = members(rule, items)
        return items + sorted(named - held)
    if side == "added":
        raise NotReplayable("an added member of an encoded set is not replayed")
    if rule.items == "comma":
        return ",".join(v for v in str(current or "").split(",") if v.strip() not in named)
    doc = decoded(current) or {}
    if not isinstance(doc, Mapping):
        raise NotReplayable("the restored column holds no object")
    if rule.items == "json_pairs":
        kept = {k: v for k, v in doc.items() if not members(rule, {k: v}) & named}
        return governance_journal.dumps(kept)
    keys = [k for k in doc.get("keys") or () if not members(rule, {"keys": [k]}) & named]
    return governance_journal.dumps({**doc, "keys": keys})


def _field_updates(
    table: str,
    name: str,
    fragment: Mapping[str, Any],
    head: Mapping[str, Any],
    *,
    at: datetime,
    types: Mapping[str, str],
) -> dict[str, Any]:
    """The columns that carry field `name`'s restrictive change onto `head`; {} when the
    record's change of it is carried by another field (a value that stopped counting)."""
    if table == "loom.runtime_overrides" and name == "value":
        return {"value": _override_value(fragment, head)}
    rule = GOVERNED_FIELDS.get((table, name))
    if rule is None:
        raise NotReplayable(f"{name} is not a governed field of {table}")
    column = rule.json_path[0] if rule.json_path else name
    kind = types.get(column, "String")
    if rule.kind == "set_diff":
        return {column: _set_diff(rule, fragment, head.get(column), kind)}
    if rule.kind == "parent_reach":
        value: Any = fragment.get("new_parent") or ""
    elif rule.kind == "presence":
        now_set = bool(fragment.get("set"))
        if now_set and head.get(column) not in (None, "", rule.default):
            return {}  # set already, at its own time: the restored row holds the change
        value = _presence(rule, now_set, kind, at)
    else:
        value = _value(fragment)
        if value is None and rule.live_when:
            return {}  # the columns its `live_when` names carry the change
    if rule.json_path:
        return {column: _with_path(head.get(column), rule.json_path[1:], value)}
    return {column: coerce(kind, value)}


def _presence(rule: FieldRule, now_set: bool, kind: str, at: datetime) -> Any:
    """A presence field set (a revocation stamp: the record's commit time) or cleared."""
    if not now_set:
        return None if nullable(kind) else coerce(kind, rule.default)
    if _base(kind) not in ("DateTime", "DateTime64"):
        raise NotReplayable("the record says the field was set, not to what")
    return as_aware_utc(at)


def _override_value(fragment: Mapping[str, Any], head: Mapping[str, Any]) -> str:
    """A runtime override's stored JSON with the limit the record committed."""
    if head.get("deleted") not in (None, 0, False):
        raise NotReplayable("the restored override is cleared")
    value = _value(fragment)
    limit = OVERRIDE_LIMITS.get(str(head.get("kind")))
    parts = limit[0] if limit else ()
    if parts:
        stored = decoded(head.get("value"))
        if not isinstance(stored, Mapping):
            raise NotReplayable("the restored override holds no object")
        value = {**stored, parts[0]: value} if len(parts) == 1 else {**stored, **value}
    return governance_journal.dumps(value)


def _new_row(
    table: str,
    key: Mapping[str, Any],
    carried: Mapping[str, Any],
    *,
    at: datetime,
    types: Mapping[str, str],
) -> dict[str, Any]:
    """A row a record created, from its key, the columns its row record carries and the
    values its row rule counts it live under; every other column takes its default."""
    rule = GOVERNED_FIELDS[(table, "")]
    live = {c: v[0] if isinstance(v, tuple) else v for c, v in rule.live_when.items()}
    row: dict[str, Any] = {}
    for column, value in {**carried, **live, **key}.items():
        if _digested(value):
            raise NotReplayable("the row record holds a column by its digest")
        row[column] = coerce(types.get(column, "String"), value)
    vcol = version_column(table)
    row[vcol] = new_version(at, types.get(vcol, "UInt64"))
    return row


def _plan_row(
    table: str,
    key: dict[str, Any],
    fragment: Mapping[str, Any],
    head: Mapping[str, Any] | None,
    *,
    at: datetime,
    types: Mapping[str, str],
    own: bool = False,
) -> Planned:
    """A row the record created (its row rule restricts on creation) or deleted."""
    if fragment.get("set"):
        if head is not None:
            return Planned(key, "held", HELD_PRESENT)
        if "row" not in fragment:
            return Planned(key, "re-issue", "the record names the row's key alone")
        row = _new_row(table, key, fragment["row"], at=at, types=types)
        return Planned(key, "apply", row=row, sets=row)
    if head is None:
        return Planned(key, "held", HELD_NO_ROW)
    if not own and newer(table, head, at):
        return Planned(key, "held", HELD_NEWER)
    return Planned(key, "re-issue", "the record deleted the row, which a replay does not delete")


def newer(table: str, head: Mapping[str, Any], at: datetime, *, strict: bool = False) -> bool:
    """Whether `head`'s version was drawn at or after `at` (with `strict`, after it)."""
    drawn = written_at(head.get(version_column(table), 0))
    if drawn is None:
        return False
    at = as_aware_utc(at)
    return drawn > at if strict else drawn >= at


def plan(
    table: str,
    entry: Mapping[str, Any],
    head: Mapping[str, Any] | None,
    *,
    at: datetime,
    types: Mapping[str, str],
    own: bool = False,
) -> Planned:
    """One entry of a record (`{key, fields}`) planned against `head`: its restored row,
    or with `own` the row this run planned for the key before (an earlier page of the same
    change, or an earlier record), which no later change in the backup can be newer than."""
    key = dict(entry.get("key") or {})
    fields: Mapping[str, Any] = entry.get("fields") or {}
    try:
        if "row" in fields:
            return _plan_row(table, key, fields["row"], head, at=at, types=types, own=own)
        if head is None:
            if table == "loom.runtime_overrides":
                return Planned(key, "re-issue", NO_OVERRIDE)
            return Planned(key, "held", HELD_NO_ROW)
        if not own and newer(table, head, at):
            return Planned(key, "held", HELD_NEWER)
        updates: dict[str, Any] = {}
        for name, fragment in fields.items():
            updates |= _field_updates(table, name, fragment, head, at=at, types=types)
        changed = {c: v for c, v in updates.items() if _comparable(head.get(c)) != _comparable(v)}
        if not changed:
            return Planned(key, "held", HELD_SAME)
        vcol = version_column(table)
        sets = {**changed, vcol: version_at(head[vcol], at, types.get(vcol, "UInt64"))}
        return Planned(key, "apply", row={**head, **sets}, sets=sets)
    except (NotReplayable, KeyError, TypeError, ValueError) as e:
        return Planned(key, "re-issue", str(e) if isinstance(e, NotReplayable) else _why(e))


def _why(e: BaseException) -> str:
    return f"the record does not fit the restored row ({type(e).__name__})"


def _comparable(value: Any) -> Any:
    """A column value as a replay compares it: a JSON text by what it holds, so a value
    written back with its keys sorted is the same value."""
    if isinstance(value, str) and value[:1] in ("{", "["):
        held = decoded(value)
        if held is not None:
            return canon(held)
    return canon(value)


# -- reading and writing ----------------------------------------------------------------------

_TYPES_SQL: Final = (
    "SELECT name, type FROM system.columns "
    "WHERE database = currentDatabase() AND table = {table:String}"
)
_PG_TYPES_SQL: Final = (
    "SELECT column_name, data_type, udt_name, datetime_precision, is_nullable "
    "FROM information_schema.columns WHERE table_schema = 'loom' AND table_name = $1"
)
# A Postgres column's type as `coerce` reads a ClickHouse one; another type is passed on
# as text.
_PG_TYPES: Final[Mapping[str, str]] = {
    "boolean": "Bool",
    "smallint": "Int64",
    "integer": "Int64",
    "bigint": "Int64",
    "real": "Float64",
    "double precision": "Float64",
    "numeric": "Decimal",
    "uuid": "UUID",
    "date": "Date",
}


async def column_types(table: str, *, ch: Any) -> dict[str, str]:
    """The table's column types: its ClickHouse table's, or with the head in Postgres the
    head's, each named as the ClickHouse type that takes the same value."""
    name = table.removeprefix("loom.")
    if head_store(table) == "postgres":
        return {str(r["column_name"]): _pg_type(r) for r in await pg.fetch(_PG_TYPES_SQL, name)}
    rows = await ch.query_all(_TYPES_SQL, params={"table": name})
    return {str(r["name"]): str(r["type"]) for r in rows}


def _pg_type(column: Mapping[str, Any]) -> str:
    data_type = str(column["data_type"])
    if data_type.startswith("timestamp"):
        kind = "DateTime" if column["datetime_precision"] == 0 else "DateTime64(6)"
    elif data_type == "ARRAY":
        element = str(column["udt_name"]).removeprefix("_")
        kind = f"Array({_PG_TYPES.get(element, 'String')})"
    else:
        kind = _PG_TYPES.get(data_type, "String")
    return f"Nullable({kind})" if column["is_nullable"] == "YES" else kind


async def heads(
    table: str,
    keys: Sequence[Mapping[str, Any]],
    *,
    ch: Any,
    tag: str = "reconcile.journal.field",
) -> dict[tuple[Any, ...], dict[str, Any]]:
    """The restored rows of `keys`, by key (`governance_fields.rows_by_key`), read whole
    from the table's head (`governance_journal.stored_rows`) under the query tag `tag`:
    ClickHouse's under FINAL at sequential consistency, or the Postgres head. A decision
    read: it decides whether a revocation is written."""
    if not keys:
        return {}
    with query_tag(tag), decision_reads():
        rows = await governance_journal.stored_rows(table, keys, client=ch)
    return {k: dict(r) for k, r in rows_by_key(table, rows).items()}


def key_of(table: str, key: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(canon(key.get(n)) for n in TABLE_KEYS[table].names)


async def write(table: str, rows: list[dict[str, Any]], *, ch: Any) -> None:
    """The planned version rows, as quorum inserts. The writes make journalled changes
    again, so they record nothing and the guard counts no bypass."""
    with (
        query_tag("reconcile.journal.field"),
        governance_journal.ungoverned("a reconcile makes a journalled change again"),
        quorum_writes(),
    ):
        await ch.insert(table, rows)


def pg_update(table: str, key: Mapping[str, Any], sets: Mapping[str, Any]) -> tuple[str, list[Any]]:
    """The update that writes one planned version of a Postgres head: the columns it
    changes, where the head's version is still below it."""
    vcol = version_column(table)
    columns = list(sets)
    names = TABLE_KEYS[table].names
    assigns = ", ".join(f"{c} = ${i}" for i, c in enumerate(columns, 1))
    where = " AND ".join(f"{n}::text = ${i}" for i, n in enumerate(names, len(columns) + 1))
    sql = f"UPDATE {table} SET {assigns} WHERE {where} AND {vcol} < ${columns.index(vcol) + 1}"
    return sql, [*sets.values(), *(str(key[n]) for n in names)]


async def write_pg(table: str, planned: Sequence[Planned]) -> None:
    """The planned versions of a Postgres head in one transaction, so a record lands whole
    or not at all. As `write`, they record nothing."""
    with governance_journal.ungoverned("a reconcile makes a journalled change again"):
        async with pg.transaction() as conn:
            for p in planned:
                sql, args = pg_update(table, p.key, p.sets)
                await conn.execute(sql, *args)
