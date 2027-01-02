"""The statements of a record rewritten in place (`records.restamp_records`): the read of
a key's records by id, any status; the insert of each record again under its id at a higher
version, which lands only while the record is still at the version read (with `whole`, only
while every record is); and the erasure form's copy of each rewritten record at the version
it was first written at, then its deletes of every other lower row of the rewritten records,
one lightweight `DELETE FROM` per record table for the whole call.

`loom.memory_records` and `loom.memory_record_fields` are `ReplacingMergeTree(version)` read
with FINAL, so the new row serves in place of the old ones; `loom.memory_record_versions`
keeps them unless the erasure form deletes them."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import governance_journal
from server.core.ch import own_write_reads
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.decision_schema import REF_FIELDS

# A key's records of one schema: the sort-key prefix of loom.memory_records,
# loom.memory_record_versions and loom.memory_record_conflicts.
_KEY: Final = (
    "org = {org:String} AND namespace = {ns:String} AND schema_name = {schema:String}"
    " AND memory_key = {key:String}"
)
_IDS: Final = "record_id IN {ids:Array(UUID)}"
# Every column, and `rid` and `state` as text: an alias of a column's own name would
# shadow the column.
_STORED: Final = f"""
SELECT *, toString(record_id) AS rid, toString(status) AS state
FROM loom.memory_records FINAL
WHERE {_KEY} AND {_IDS}
LIMIT {{lim:UInt32}}"""
_VERSIONS: Final = f"""
SELECT toString(record_id) AS rid, version
FROM loom.memory_records FINAL
WHERE {_KEY} AND {_IDS}
LIMIT {{lim:UInt32}}"""
_STATES: Final = f"""
SELECT toString(record_id) AS rid, toString(status) AS state
FROM loom.memory_records FINAL
WHERE {_KEY} AND {_IDS}
LIMIT {{lim:UInt32}}"""
_ACTIVE: Final = f"""
SELECT toString(record_id) AS rid
FROM loom.memory_records FINAL
WHERE {_KEY} AND status = 'active' AND tombstoned_at IS NULL
LIMIT {{lim:UInt32}}"""
# The field rows of the records over the whole sort key of loom.memory_record_fields: the
# org, namespace and schema, the field names and the ids.
_FIELD_ROWS: Final = (
    "org = {org:String} AND namespace = {ns:String} AND schema_name = {schema:String}"
    " AND field_name IN {names:Array(String)} AND record_id IN {ids:Array(UUID)}"
)
_FIELDS: Final = f"""
SELECT toString(record_id) AS rid, field_name, field_type, value_string, value_number, value_bool,
  toString(value_state) AS state, toString(evidence_id) AS evidence
FROM loom.memory_record_fields FINAL
WHERE {_FIELD_ROWS}
LIMIT {{lim:UInt32}}"""
# Each record again from its stored row, while that row is still at the version read, and
# with {whole} only while every row of {ids} is, judged over the statement's one read of
# them: the values the call changes come from {vals}, one tuple per id. Computed columns
# take new names, so no expression or filter reads a shadowed column.
_RESTAMP: Final = f"""
INSERT INTO loom.memory_records
    (record_id, org, namespace, schema_id, schema_name, memory_key,
     memory_id, identity_agent, user_id, session_id, record_json,
     status, valid_at, valid_to, version, created_at, updated_at,
     tombstoned_at, input_namespaces, label_set_id, reach_removed, derived_from_run,
     source_class)
SELECT
    record_id, org, namespace, schema_id, schema_name, memory_key,
    memory_id, identity_agent, user_id, session_id, tupleElement(v, 1) AS new_json,
    tupleElement(v, 2) AS new_status, tupleElement(v, 5) AS new_valid_at,
    tupleElement(v, 3) AS new_valid_to, {{ver:UInt64}} AS new_version, created_at,
    {{now:DateTime}} AS new_updated_at, tupleElement(v, 4) AS new_tombstoned_at,
    input_namespaces, label_set_id, reach_removed, derived_from_run, source_class
FROM (
    SELECT *, indexOf({{ids:Array(UUID)}}, record_id) AS i,
      arrayElement({{vals:Array(Tuple(String, String, Nullable(DateTime), Nullable(DateTime),
        Nullable(DateTime)))}}, i) AS v,
      version = arrayElement({{vers:Array(UInt64)}}, i) AS as_read,
      countIf(as_read) OVER () AS held
    FROM loom.memory_records FINAL
    WHERE {_KEY} AND {_IDS})
WHERE as_read AND (NOT {{whole:Bool}} OR held = length({{ids:Array(UUID)}}))"""
_LANDED: Final = f"""
SELECT toString(record_id) AS rid
FROM loom.memory_records FINAL
WHERE {_KEY} AND {_IDS} AND version = {{ver:UInt64}}
LIMIT {{lim:UInt32}}"""
_SYNC: Final = " SETTINGS lightweight_deletes_sync = 2"
# The two sides of a conflict row: each names a record and holds its value of the field.
SIDES: Final = ("prior", "incoming")


def ref_holds(ref: str) -> str:
    """`ref`, an expression of a person ref's JSON text (`decision_people.to_record`),
    holding one of {person_keys}."""
    return f"hasAny(JSONExtract({ref}, 'keys', 'Array(String)'), {{person_keys:Array(String)}})"


def ref_field_holds(ref: str) -> str:
    """A row of an owner or decision maker ref (`field_name`) whose ref, the JSON text
    `ref`, holds one of {person_keys}."""
    fields = ", ".join(f"'{f}'" for f in REF_FIELDS)
    return f"field_name IN ({fields}) AND {ref_holds(ref)}"


def conflict_holds(side: str) -> str:
    """A conflict row of an owner or decision maker ref whose `side` holds one of
    {person_keys}. A record write stores a side as the JSON of the record's value, which
    for a ref is its JSON text: the ref is that side's JSON string."""
    return ref_field_holds(f"JSONExtractString({side}_value)")


_BELOW: Final = f"{_IDS} AND version < {{ver:UInt64}}"
# Each record's first version: its lowest row below the rewrite's in either record table.
# A record is paired with the memory version it was written with by that stamp
# (`redaction.kind_records`).
_FIRSTS: Final = f"""
SELECT toString(record_id) AS rid, min(version) AS first
FROM (
    SELECT record_id, version FROM loom.memory_record_versions WHERE {_KEY} AND {_BELOW}
    UNION ALL
    SELECT record_id, version FROM loom.memory_records WHERE {_KEY} AND {_BELOW})
GROUP BY record_id
LIMIT {{lim:UInt32}}"""
# The erasure form's deletes: every row of the records below the version the call wrote
# but each record's copy {kept} at its first version in the mirror, and every conflict row
# naming one of them (it holds that record's value of a field), or with {person_keys} only
# those of an owner or decision maker ref whose side naming one holds one of the keys, the
# only ones that hold what the rewrite removes.
_SCRUBS: Final = (
    f"DELETE FROM loom.memory_records WHERE {_KEY} AND {_BELOW}{_SYNC}",
    f"DELETE FROM loom.memory_record_fields WHERE {_FIELD_ROWS} AND version < {{ver:UInt64}}"
    f"{_SYNC}",
    f"DELETE FROM loom.memory_record_versions WHERE {_KEY} AND {_BELOW}"
    " AND (record_id, version, record_json) NOT IN {kept:Array(Tuple(UUID, UInt64, String))}"
    f"{_SYNC}",
)
_NAMING: Final = (
    f"{_KEY} AND (prior_record_id IN {{ids:Array(UUID)}} OR incoming_record_id IN"
    " {ids:Array(UUID)})"
)
_CONFLICTS: Final = f"DELETE FROM loom.memory_record_conflicts WHERE {_NAMING}{_SYNC}"
_CONFLICTS_HOLDING: Final = (
    f"DELETE FROM loom.memory_record_conflicts WHERE {_KEY} AND ("
    + " OR ".join(f"({s}_record_id IN {{ids:Array(UUID)}} AND {conflict_holds(s)})" for s in SIDES)
    + f"){_SYNC}"
)


class Restamp(NamedTuple):
    """The values a rewrite writes over a record's stored row."""

    record_json: str
    status: str
    valid_to: datetime | None
    tombstoned_at: datetime | None
    valid_at: datetime | None


class StoredRecord(NamedTuple):
    """A record's stored row, as a rewrite reads it: its status and version, and the row's
    columns."""

    status: str
    version: int
    row: Mapping[str, Any]


class StoredField(NamedTuple):
    """A record's stored field row, as a rewrite reads it: its text, state and evidence,
    and the type, number and boolean it holds, which a rewrite that writes the row again
    as stored takes from it."""

    value_string: str
    value_state: str
    evidence_id: str | None
    field_type: str
    value_number: float
    value_bool: bool


def _params(org: str, namespace: str, schema: str, memory_key: str) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "schema": schema, "key": memory_key}


async def stored(
    org: str,
    namespace: str,
    schema: str,
    memory_key: str,
    record_ids: Collection[str],
    field_names: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> tuple[dict[str, StoredRecord], set[str], dict[str, dict[str, StoredField]]]:
    """Read sequentially: the records `record_ids` of the key, any status; the key's active
    record ids; and each record's field rows of `field_names` by name."""
    client = ch or _default_client()
    ids = sorted(set(record_ids))
    params = _params(org, namespace, schema, memory_key) | {"ids": ids}
    names = sorted(set(field_names))
    with own_write_reads():
        rows = await client.query_all(_STORED, params | {"lim": len(ids)})
        active = await client.query_all(_ACTIVE, params | {"lim": 1_000})
        fields = await client.query_all(
            _FIELDS, params | {"names": names, "lim": len(names) * len(ids)}
        )
    records = {
        str(r["rid"]): StoredRecord(
            str(r["state"]),
            int(r["version"]),
            {k: v for k, v in r.items() if k not in ("rid", "state")} | {"status": str(r["state"])},
        )
        for r in rows
    }
    by_record: dict[str, dict[str, StoredField]] = {}
    for f in fields:
        evidence = str(f["evidence"] or "")
        by_record.setdefault(str(f["rid"]), {})[str(f["field_name"])] = StoredField(
            str(f["value_string"]),
            str(f["state"]),
            evidence or None,
            str(f["field_type"]),
            float(f["value_number"]),
            bool(f["value_bool"]),
        )
    return records, {str(r["rid"]) for r in active}, by_record


async def versions(
    org: str,
    namespace: str,
    schema: str,
    memory_key: str,
    record_ids: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> tuple[dict[str, int], set[str]]:
    """Read sequentially: the version of each record of `record_ids` the key holds, any
    status, and the key's active record ids; no column else."""
    client = ch or _default_client()
    ids = sorted(set(record_ids))
    params = _params(org, namespace, schema, memory_key) | {"ids": ids}
    with own_write_reads():
        rows = await client.query_all(_VERSIONS, params | {"lim": len(ids)})
        active = await client.query_all(_ACTIVE, params | {"lim": 1_000})
    return {str(r["rid"]): int(r["version"]) for r in rows}, {str(r["rid"]) for r in active}


async def record_states(
    org: str,
    namespace: str,
    schema: str,
    memory_key: str,
    record_ids: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, str]:
    """Read sequentially: the status of each record of `record_ids` the key holds; no
    column else."""
    client = ch or _default_client()
    ids = sorted(set(record_ids))
    params = _params(org, namespace, schema, memory_key) | {"ids": ids}
    with own_write_reads():
        rows = await client.query_all(_STATES, params | {"lim": len(ids)})
    return {str(r["rid"]): str(r["state"]) for r in rows}


async def restamp(
    org: str,
    namespace: str,
    schema: str,
    memory_key: str,
    values: Mapping[str, Restamp],
    read_versions: Mapping[str, int],
    *,
    version: int,
    now: datetime,
    whole: bool,
    ch: _CHClient | None = None,
) -> set[str]:
    """Write each record of `values` again at `version` with its new values, only while it
    is still at its version in `read_versions`; with `whole`, none unless every one is.
    Answers the ids whose row landed."""
    client = ch or _default_client()
    ids = sorted(values)
    params = _params(org, namespace, schema, memory_key) | {
        "ids": ids,
        "vals": [tuple(values[i]) for i in ids],
        "vers": [read_versions[i] for i in ids],
        "ver": version,
        "now": now,
        "whole": whole,
    }
    with own_write_reads():
        await client.execute(_RESTAMP, params)
        back = await client.query_all(_LANDED, params | {"lim": len(ids)})
    return {str(r["rid"]) for r in back}


async def delete_below(
    org: str,
    namespace: str,
    schema: str,
    memory_key: str,
    rows: Mapping[str, Mapping[str, Any]],
    field_names: Collection[str],
    *,
    version: int,
    conflict_keys: Collection[str] | None = None,
    ch: _CHClient | None = None,
) -> None:
    """The erasure form, for the records `rows` rewritten at `version` (record id -> its row
    as written): each row written again at the version its record was first written at
    (`_FIRSTS`), into `loom.memory_records`, whose view copies it into
    `loom.memory_record_versions`; then every row of the records below `version` in the
    three record tables but that copy in the mirror (in `loom.memory_record_fields`, those
    of `field_names`), and every conflict row naming one (with `conflict_keys`, one of an
    owner or decision maker ref whose side naming one holds one of these person keys), one
    statement per table for all of them. The copy keeps the stamp by which the record is
    paired with the memory version it was written with (`redaction.kind_records`), and
    holds the rewrite's values alone, so nothing the rewrite removed."""
    if not rows:
        return
    client = ch or _default_client()
    params = _params(org, namespace, schema, memory_key) | {
        "ids": sorted(rows),
        "names": sorted(set(field_names)),
        "ver": version,
    }
    with own_write_reads():
        read = await client.query_all(_FIRSTS, params | {"lim": len(rows)})
    firsts = sorted((str(r["rid"]), int(r["first"])) for r in read)
    if firsts:
        await client.insert("loom.memory_records", [{**rows[r], "version": f} for r, f in firsts])
    params["kept"] = [(r, f, rows[r]["record_json"]) for r, f in firsts]
    conflicts = _CONFLICTS
    if conflict_keys is not None:
        conflicts = _CONFLICTS_HOLDING
        params["person_keys"] = sorted(set(conflict_keys))
    with governance_journal.not_journalled("store.superseded"):
        for sql in (*_SCRUBS, conflicts):
            await client.execute(sql, params)
