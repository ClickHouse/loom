"""The keyed record head read a finding takes (`records.key_heads`'s statement) on
clickhouse-local, against `loom.memory_records` as schema.sql has it: the newest active,
untombstoned record of each (namespace, schema, key) asked for, in the org asked for, and
no other; and the primary key narrows the read by all four key columns."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.memory.store.records import _KEY_HEADS
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

COLUMNS = (
    "org, namespace, schema_name, memory_key, record_id, identity_agent, user_id, session_id, "
    "record_json, status, version, created_at, tombstoned_at"
)


def _row(org: str, ns: str, key: str, n: int, *, status: str = "active", gone: bool = False) -> str:
    rid = f"00000000-0000-0000-0000-{n:012d}"
    tombstoned = "now()" if gone else "NULL"
    return (
        f"('{org}', '{ns}', 'finding', '{key}', '{rid}', 'bot', 'bo@example.com', 's1', "
        f"'{{\"item\":\"issue://example/app/{n}\"}}', '{status}', {n}, now(), {tombstoned})"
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
        "number, now(), NULL FROM numbers(100000)"
    )

    rows = run([ddl("memory_records"), insert], f"EXPLAIN indexes = 1 {_KEY_HEADS}", PARAMS)

    primary = "\n".join(r["explain"] for r in rows).split("PrimaryKey", 1)[1]
    keys = primary.split("Condition", 1)[0]
    assert all(c in keys for c in ("org", "namespace", "schema_name", "memory_key"))
    granules = re.search(r"Granules: (\d+)/(\d+)", primary)
    assert granules is not None
    # one granule a key at most, of the dozen the rows fill
    assert int(granules.group(1)) <= 3 < int(granules.group(2))
