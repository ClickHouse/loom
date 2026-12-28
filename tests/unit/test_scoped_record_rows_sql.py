"""The record read a finding takes (`records.scoped_record_rows`'s statement) on
clickhouse-local, against `loom.memory_records` as schema.sql has it: the newest active,
untombstoned record of each (namespace, schema, key) asked for, in the org asked for, that
the namespace itself holds and the request's label scope admits, and whose `valid_to` has
not passed unless it is a kind's, or whatever the request may see or its end for a finding's
record write, and no other; and the primary key narrows the read by all four key columns.
With it, the class that read and the record write's fold read (`_ACTIVE_RECORDS_OF_KEY`)
return: the one the record stores, '' for a record an older build wrote, which the reads
serve as copied."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest

from server.core import ch as ch_module
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.memory.app import records as memory_records
from server.memory.store import records as records_store
from server.memory.store.records import _ACTIVE_RECORDS_OF_KEY, _SCOPED_RECORD_ROWS, _active
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

COLUMNS = (
    "org, namespace, schema_name, memory_key, record_id, identity_agent, user_id, session_id, "
    "record_json, status, version, created_at, tombstoned_at, source_class, label_set_id, "
    "reach_removed, valid_to"
)
# A removal entry the reader does not hold: a record of the target that carries it is hidden.
LAPSED = "ops#1:everyone"
SHADOW = shadow_of("eng")


def _row(
    org: str,
    ns: str,
    key: str,
    n: int,
    *,
    status: str = "active",
    gone: bool = False,
    cls: str = "",
    label_set_id: int = 0,
    removed: tuple[str, ...] = (),
    ends: str = "NULL",
    schema: str = "finding",
) -> str:
    rid = f"00000000-0000-0000-0000-{n:012d}"
    tombstoned = "now()" if gone else "NULL"
    return (
        f"('{org}', '{ns}', '{schema}', '{key}', '{rid}', 'bot', 'bo@example.com', 's1', "
        f"'{{\"item\":\"issue://example/app/{n}\"}}', '{status}', {n}, now(), {tombstoned}, "
        f"'{cls}', {label_set_id}, {list(removed)!r}, {ends})"
    )


def _insert(*rows: str) -> str:
    return f"INSERT INTO loom.memory_records ({COLUMNS}) VALUES {', '.join(rows)}"


ROWS = [
    _row("acme", "eng", "k1", 1, status="superseded"),
    _row("acme", "eng", "k1", 2),
    _row("acme", "eng", "k2", 3, gone=True),
    _row("acme", "ops", "k1", 4),
    _row("other", "eng", "k1", 5),
]
REFS = [("eng", "finding", "k1"), ("eng", "finding", "k2"), ("eng", "finding", "k3")]


def _scoped(monkeypatch: pytest.MonkeyPatch, scope: LabelScope | None = None) -> list[Any]:
    """The targets each scope read was asked for, the request's scope being `scope` over
    them (the plain filter when None)."""
    asked: list[Any] = []

    async def scope_of(org: str, targets: Any) -> LabelScope:
        asked.append(sorted(targets))
        return scope or LabelScope(targets=tuple(sorted(targets)))

    monkeypatch.setattr(label_scope, "scope", scope_of)
    return asked


def _read(*setup: str, refs: Any = REFS) -> list[dict[str, Any]]:
    ch = LocalCH(ddl("memory_records"), *setup)
    return asyncio.run(records_store.scoped_record_rows("acme", refs, ch=ch))  # type: ignore[arg-type]


def test_each_key_reads_its_newest_active_record_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _scoped(monkeypatch)

    rows = _read(_insert(*ROWS))

    assert asked == [["eng"]]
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
    assert row["reach_removed"] == []


def test_a_record_carrying_a_removal_the_reader_does_not_hold_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read serves a record whose removal lapsed for the reader, or hides
    one that carries no such entry: each record is judged by its own entries."""
    _scoped(monkeypatch, LabelScope(targets=("eng",), unheld={"eng": (LAPSED,)}))
    rows_in = [_row("acme", "eng", "k1", 1, removed=(LAPSED,)), _row("acme", "eng", "k2", 2)]

    rows = _read(_insert(*rows_in))

    assert [r["memory_key"] for r in rows] == ["k2"]


def test_a_reader_who_holds_the_removal_reads_the_record_with_its_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scoped(monkeypatch)

    (row,) = _read(_insert(_row("acme", "eng", "k1", 1, removed=(LAPSED,))))

    assert (row["memory_key"], row["reach_removed"]) == ("k1", [LAPSED])


def test_a_shadow_version_is_left_out_beside_the_target_s_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a version the target's derived shadow holds answers for the target's
    key, even one of a label set the reader reads: a finding links only from the version
    the namespace itself holds, and is titled with that version's text."""
    _scoped(monkeypatch, LabelScope(targets=("eng",), shadows={SHADOW: (7,)}))
    rows_in = [
        _row("acme", "eng", "k1", 1),
        _row("acme", SHADOW, "k1", 2, label_set_id=7),
        _row("acme", SHADOW, "k2", 3, label_set_id=7),
    ]

    rows = _read(_insert(*rows_in))

    assert [(r["namespace"], r["memory_key"], r["record_json"]) for r in rows] == [
        ("eng", "k1", '{"item":"issue://example/app/1"}')
    ]


def test_only_the_triples_asked_for_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read binds each (namespace, schema, key) asked for: a key another namespace was
    asked for is not answered for this one."""
    asked = _scoped(monkeypatch)
    rows_in = [_row("acme", "eng", "k1", 1), _row("acme", "ops", "k1", 2)]
    refs = [("eng", "finding", "k1"), ("ops", "finding", "k2")]

    rows = _read(_insert(*rows_in), refs=refs)

    assert asked == [["eng", "ops"]]
    assert [(r["namespace"], r["memory_key"]) for r in rows] == [("eng", "k1")]


def test_every_value_is_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org, the keys and the label condition's names and entries are parameters of the
    statement, never text in it, and the read runs under its step tag after the caller's."""
    _scoped(monkeypatch, LabelScope(targets=("eng",), unheld={"eng": (LAPSED,)}))
    sent: list[tuple[str, dict[str, Any], str]] = []

    class Recording:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            sent.append((sql, params, ch_module.current_query_tag()))
            return []

    with ch_module.query_tag("knowledge.links.confirm"):
        asyncio.run(records_store.scoped_record_rows("acme", REFS, ch=Recording()))  # type: ignore[arg-type]

    ((sql, params, tag),) = sent
    assert params["org"] == "acme" and params["keys"] == REFS
    bound = {str(e) for v in params.values() for e in (v if isinstance(v, list) else [v])}
    assert {"eng", LAPSED} <= bound
    assert "'eng'" not in sql and LAPSED not in sql and "acme" not in sql
    assert tag == "knowledge.links.confirm knowledge.links.records"


def test_a_write_reads_the_namespace_s_own_record_whatever_the_request_may_see(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a finding's record write reads under its writer's label scope, or reads
    a shadow's row: it decides on the namespace's own record whatever its entries, and
    loads no scope."""
    asked = _scoped(monkeypatch, LabelScope(targets=("eng",), unheld={"eng": (LAPSED,)}))
    rows_in = [_row("acme", "eng", "k1", 1, removed=(LAPSED,)), _row("acme", SHADOW, "k2", 2)]
    ch = LocalCH(ddl("memory_records"), _insert(*rows_in))
    refs = [("eng", "finding", "k1"), ("eng", "finding", "k2")]

    rows = asyncio.run(records_store.scoped_record_rows("acme", refs, for_write=True, ch=ch))  # type: ignore[arg-type]

    assert asked == []
    assert [(r["namespace"], r["memory_key"], r["reach_removed"]) for r in rows] == [
        ("eng", "k1", [LAPSED])
    ]


def test_a_read_leaves_out_a_record_past_its_valid_to_and_a_write_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a links read or a confirmation is served a finding's record whose
    `valid_to` has passed, or a kind's record past its end is left out, which every read
    serves, or when the record write that stored such a record no longer reads it: the
    write links the record it stored whatever its end."""
    _scoped(monkeypatch)
    ended = "now() - INTERVAL 1 HOUR"
    rows_in = [
        _row("acme", "eng", "k1", 1, ends=ended),
        _row("acme", "eng", "k2", 2, ends="now() + INTERVAL 1 HOUR"),
        _row("acme", "eng", "k3", 3, ends=ended, schema="hypothesis"),
    ]
    ch = LocalCH(ddl("memory_records"), _insert(*rows_in))
    refs = [("eng", "finding", "k1"), ("eng", "finding", "k2"), ("eng", "hypothesis", "k3")]

    read = asyncio.run(records_store.scoped_record_rows("acme", refs, ch=ch))  # type: ignore[arg-type]
    written = asyncio.run(records_store.scoped_record_rows("acme", refs, for_write=True, ch=ch))  # type: ignore[arg-type]

    assert [r["memory_key"] for r in read] == ["k2", "k3"]
    assert [r["memory_key"] for r in written] == ["k1", "k2", "k3"]


def test_no_key_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _scoped(monkeypatch)
    assert _read(refs=[]) == [] and asked == []


def test_the_records_come_back_as_heads_with_their_removals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`target_records` keys each row by its (namespace, schema, key) and carries the
    writer, the class and the removal entries a finding's link copies."""
    _scoped(monkeypatch)
    ch = LocalCH(ddl("memory_records"), _insert(_row("acme", "eng", "k1", 1, removed=(LAPSED,))))
    monkeypatch.setattr(records_store, "_default_client", lambda: ch)

    heads = asyncio.run(memory_records.target_records("acme", [("eng", "finding", "k1")]))

    head = heads[("eng", "finding", "k1")]
    assert (head.record_id, head.agent, head.user_id, head.reach_removed) == (
        "00000000-0000-0000-0000-000000000001",
        "bot",
        "bo@example.com",
        (LAPSED,),
    )


def test_the_primary_key_narrows_the_read_by_every_key_column() -> None:
    insert = (
        f"INSERT INTO loom.memory_records ({COLUMNS}) SELECT 'acme', 'eng', 'finding', "
        "concat('k', toString(number)), generateUUIDv4(), 'bot', 'bo', 's1', '{}', 'active', "
        "number, now(), NULL, '', 0, [], NULL FROM numbers(100000)"
    )
    params: dict[str, Any] = {
        "org": "acme",
        "keys": [("eng", "finding", "k1"), ("eng", "finding", "k2")],
    }
    sql = label_scope.fill(_SCOPED_RECORD_ROWS, LabelScope(targets=("eng",)), params)

    rows = run([ddl("memory_records"), insert], f"EXPLAIN indexes = 1 {sql}", params)

    primary = "\n".join(r["explain"] for r in rows).split("PrimaryKey", 1)[1]
    keys = primary.split("Condition", 1)[0]
    assert all(c in keys for c in ("org", "namespace", "schema_name", "memory_key"))
    granules = re.search(r"Granules: (\d+)/(\d+)", primary)
    assert granules is not None
    # one granule a key at most, of the dozen the rows fill
    assert int(granules.group(1)) <= 3 < int(granules.group(2))


def test_a_record_reads_the_class_it_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the read drops the class, or returns a superseded version's: a finding's
    node is fenced by it, and a record an older build wrote returns ''."""
    _scoped(monkeypatch)
    rows_in = [
        _row("acme", "eng", "k1", 1, status="superseded", cls="imported"),
        _row("acme", "eng", "k1", 2, cls="external"),
        _row("acme", "eng", "k2", 3),
    ]

    rows = _read(_insert(*rows_in))

    assert {r["memory_key"]: r["source_class"] for r in rows} == {"k1": "external", "k2": ""}


def test_the_fold_reads_the_class_each_namespace_s_active_record_stores() -> None:
    """Fails when the record write's read of a key's active records drops the class the
    fold stores and serves by: each namespace's newest active record returns its own, and
    one an older build wrote returns '', which the fold reads as copied."""
    rows_in = [
        _row("acme", "eng", "k1", 1, status="superseded", cls="imported"),
        _row("acme", "eng", "k1", 2, cls="derived"),
        _row("acme", SHADOW, "k1", 3),
    ]
    sql = _ACTIVE_RECORDS_OF_KEY.replace("/*writer*/", "")
    params = {"org": "acme", "names": ["eng", SHADOW], "schema": "finding", "key": "k1"}

    held = [_active(r) for r in run([ddl("memory_records"), _insert(*rows_in)], sql, params)]

    assert [(h.namespace, h.version, h.source_class) for h in held] == [
        ("eng", 2, "derived"),
        (SHADOW, 3, ""),
    ]
