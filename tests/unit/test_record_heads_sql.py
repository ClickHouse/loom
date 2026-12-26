"""The keyed record head read a finding takes (`records.key_heads`'s statement) on
clickhouse-local, against `loom.memory_records` as schema.sql has it: the newest active,
untombstoned record of each (namespace, schema, key) asked for, in the org asked for, and
no other; and the primary key narrows the read by all four key columns. With it, the class
that read and the record write's fold read (`_ACTIVE_RECORDS_OF_KEY`) return: the one the
head stores, '' for a record an older build wrote, which the reads serve as copied."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.memory.store.records import _ACTIVE_RECORDS_OF_KEY, _KEY_HEADS, _active
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

COLUMNS = (
    "org, namespace, schema_name, memory_key, record_id, identity_agent, user_id, session_id, "
    "record_json, status, version, created_at, tombstoned_at, source_class"
)


def _row(
    org: str,
    ns: str,
    key: str,
    n: int,
    *,
    status: str = "active",
    gone: bool = False,
    cls: str = "",
) -> str:
    rid = f"00000000-0000-0000-0000-{n:012d}"
    tombstoned = "now()" if gone else "NULL"
    return (
        f"('{org}', '{ns}', 'finding', '{key}', '{rid}', 'bot', 'bo@example.com', 's1', "
        f"'{{\"item\":\"issue://example/app/{n}\"}}', '{status}', {n}, now(), {tombstoned}, "
        f"'{cls}')"
    )


ROWS = [
    _row("acme", "eng", "k1", 1, status="superseded"),
    _row("acme", "eng", "k1", 2),
    _row("acme", "eng", "k2", 3, gone=True),
    _row("acme", "ops", "k1", 4),
    _row("other", "eng", "k1", 5),
]
PARAMS: dict[str, Any] = {
    "org": "acme",
    "keys": [("eng", "finding", "k1"), ("eng", "finding", "k2"), ("eng", "finding", "k3")],
}


def test_each_key_reads_its_newest_active_record_and_no_other() -> None:
    insert = f"INSERT INTO loom.memory_records ({COLUMNS}) VALUES {', '.join(ROWS)}"

    rows = run([ddl("memory_records"), insert], _KEY_HEADS, PARAMS)

    assert [(r["namespace"], r["memory_key"], r["rid"]) for r in rows] == [
        ("eng", "k1", "00000000-0000-0000-0000-000000000002")
    ]
    (row,) = rows
    assert (row["identity_agent"], row["user_id"], row["session_id"]) == (
        "bot",
        "bo@example.com",
        "s1",
    )
    assert row["record_json"] == '{"item":"issue://example/app/2"}'


def test_the_primary_key_narrows_the_read_by_every_key_column() -> None:
    insert = (
        f"INSERT INTO loom.memory_records ({COLUMNS}) SELECT 'acme', 'eng', 'finding', "
        "concat('k', toString(number)), generateUUIDv4(), 'bot', 'bo', 's1', '{}', 'active', "
        "number, now(), NULL, '' FROM numbers(100000)"
    )

    rows = run([ddl("memory_records"), insert], f"EXPLAIN indexes = 1 {_KEY_HEADS}", PARAMS)

    primary = "\n".join(r["explain"] for r in rows).split("PrimaryKey", 1)[1]
    keys = primary.split("Condition", 1)[0]
    assert all(c in keys for c in ("org", "namespace", "schema_name", "memory_key"))
    granules = re.search(r"Granules: (\d+)/(\d+)", primary)
    assert granules is not None
    # one granule a key at most, of the dozen the rows fill
    assert int(granules.group(1)) <= 3 < int(granules.group(2))


def test_a_head_reads_the_class_its_record_stores() -> None:
    """Fails when the head read drops the class, or returns a superseded version's: a
    finding's node is fenced by it, and a head an older build wrote returns ''."""
    rows_in = [
        _row("acme", "eng", "k1", 1, status="superseded", cls="imported"),
        _row("acme", "eng", "k1", 2, cls="external"),
        _row("acme", "eng", "k2", 3),
    ]
    insert = f"INSERT INTO loom.memory_records ({COLUMNS}) VALUES {', '.join(rows_in)}"

    rows = run([ddl("memory_records"), insert], _KEY_HEADS, PARAMS)

    assert {r["memory_key"]: r["source_class"] for r in rows} == {"k1": "external", "k2": ""}


def test_the_fold_reads_the_class_each_namespace_s_active_record_stores() -> None:
    """Fails when the record write's read of a key's active records drops the class the
    fold stores and serves by: each namespace's newest active record returns its own, and
    one an older build wrote returns '', which the fold reads as copied."""
    rows_in = [
        _row("acme", "eng", "k1", 1, status="superseded", cls="imported"),
        _row("acme", "eng", "k1", 2, cls="derived"),
        _row("acme", "eng-shadow", "k1", 3),
    ]
    insert = f"INSERT INTO loom.memory_records ({COLUMNS}) VALUES {', '.join(rows_in)}"
    sql = _ACTIVE_RECORDS_OF_KEY.replace("/*writer*/", "")
    params = {"org": "acme", "names": ["eng", "eng-shadow"], "schema": "finding", "key": "k1"}

    held = [_active(r) for r in run([ddl("memory_records"), insert], sql, params)]

    assert [(h.namespace, h.version, h.source_class) for h in held] == [
        ("eng", 2, "derived"),
        ("eng-shadow", 3, ""),
    ]
