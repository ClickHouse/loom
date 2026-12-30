"""memory.record.query about a world time beside a person's kept record
(`record_query._build_record_query_at`, `past_time_records.query_at`).

A labelled record sits in its namespace's derived shadow. A person's kept record of the
same key is filed under that person's user in the same shadow, read by that person alone,
and supersedes nothing: every other reader is served the shared record. So the record
that applied at a world time is chosen, for a reader who cannot read the kept record,
among the other records of the key, and the answer and the statements the read sends are
those of a world without the kept record. A hidden record that did take a readable
record's place still hides its key (`test_label_scope_serving_reads`)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import AdmitContext, LabelScope
from server.core.past_time import resolve_instants
from server.memory.api.models_records import MemoryRecordQueryInput
from server.memory.app import past_time, past_time_records
from server.memory.domain.decision_schema import SCHEMA_NAME as DECISION
from server.memory.store import record_query
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "team"
SHADOW = naming.shadow_of(NS)
KEY = "db-choice"
# The shared labelled record, and the person p's kept record of the key, written later.
SHARED, KEPT = "00000000-0000-0000-0000-0000000000b1", "00000000-0000-0000-0000-0000000000b2"
SHARED_SET, KEPT_SET = 7, 9
WORLD = datetime(2026, 1, 5, tzinfo=UTC)
_SCHEMA_ID = "11111111-1111-1111-1111-111111111111"

# The reader r reads the shared record's set; p reads both. Each scope knows the kept set,
# as the loader finds it when it loads the shadow's sets.
READER = LabelScope(
    targets=(NS,), shadows={SHADOW: (SHARED_SET,)}, kept={SHADOW: frozenset({KEPT_SET})}
)
PERSON = LabelScope(
    targets=(NS,),
    shadows={SHADOW: (SHARED_SET, KEPT_SET)},
    kept={SHADOW: frozenset({KEPT_SET})},
)

_COLUMNS = (
    "record_id, org, namespace, schema_id, schema_name, memory_key, user_id, record_json,"
    " status, created_at, updated_at, version, label_set_id"
)


def _row(rid: str, schema: str, user: str, created: str, version: int, label_set: int) -> str:
    return (
        f"('{rid}', '{ORG}', '{SHADOW}', '{_SCHEMA_ID}', '{schema}', '{KEY}', '{user}',"
        f" '{{}}', 'active', '{created}', '{created}', {version}, {label_set})"
    )


def _rows(schema: str, *, kept: bool) -> list[str]:
    rows = [_row(SHARED, schema, "-", "2026-01-01 00:00:00", 10, SHARED_SET)]
    if kept:
        rows.append(_row(KEPT, schema, "p", "2026-01-02 00:00:00", 20, KEPT_SET))
    return rows


def _setup(schema: str, *, kept: bool, sets: tuple[str, ...] = ()) -> list[str]:
    """The record tables holding the shared record, and p's kept one with `kept`, each as
    its current row and its one version; `sets` are rows of `loom.label_sets`."""
    values = ", ".join(_rows(schema, kept=kept))
    setup = [
        ddl("memory_record_versions"),
        ddl("memory_records"),
        ddl("memory_record_fields"),
        f"INSERT INTO loom.memory_record_versions ({_COLUMNS}) VALUES {values}",
        f"INSERT INTO loom.memory_records ({_COLUMNS}) VALUES {values}",
    ]
    if sets:
        setup += [ddl("label_sets"), "INSERT INTO loom.label_sets VALUES " + ", ".join(sets)]
    return setup


def _served(schema: str, label: LabelScope, *, kept: bool, sets: tuple[str, ...] = ()) -> list:
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=schema)
    sql, params = record_query._build_record_query_at(query, 1_000, WORLD, label)
    return [r["rid"] for r in run(_setup(schema, kept=kept, sets=sets), sql, params)]


@pytest.mark.parametrize("schema", [DECISION, "plan"])
def test_another_persons_kept_record_never_decides_a_key_at_a_world_time(schema: str) -> None:
    """Fails when the record that applied is chosen before the label condition: p's kept
    record, written last, is chosen for the key and then hidden, so r is served nothing
    where a world without it serves the shared record. p is served its kept record, the
    newer of the two it reads."""
    assert _served(schema, READER, kept=True) == _served(schema, READER, kept=False) == [SHARED]
    assert _served(schema, PERSON, kept=True) == [KEPT]


# A capped shadow's label sets, two of them stored: the shared record's, which r holds
# every entry of, and p's kept set, which the loader did not reach.
_SETS = (
    f"('{ORG}', '{SHADOW}', {SHARED_SET}, ['other#1'], now64(3), '', 0, 1, 0, 0)",
    f"('{ORG}', '{SHADOW}', {KEPT_SET}, ['user:p#kept'], now64(3), '', 0, 1, 0, 0)",
)


def test_a_kept_set_a_capped_shadow_did_not_load_never_decides_a_key() -> None:
    """Fails when the kept sets are read from the loaded copy alone: in a shadow whose sets
    were read short, p's kept set is found in SQL beside the sets r reads there."""
    capped = LabelScope(
        targets=(NS,),
        shadows={SHADOW: (SHARED_SET,)},
        capped=frozenset({SHADOW}),
        org=ORG,
        admit=AdmitContext(allowed=frozenset({"other#1"}), reader="r"),
    )
    assert _served("plan", capped, kept=True, sets=_SETS) == [SHARED]


def test_a_capped_shadow_whose_sets_are_not_in_clickhouse_lets_no_unread_row_decide() -> None:
    """Fails when, under a scope whose sets no statement can read (`admit` None), a row of
    a set the loader did not reach decides a key: in such a capped shadow no row the
    reader cannot read is chosen."""
    capped = LabelScope(targets=(NS,), shadows={SHADOW: (SHARED_SET,)}, capped=frozenset({SHADOW}))
    assert _served("plan", capped, kept=True) == [SHARED]


class _Recording(LocalCH):
    """A clickhouse-local client that keeps each statement and its parameters."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return await super().query_all(sql, params, **kw)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


async def _query_at(
    monkeypatch: pytest.MonkeyPatch, *, kept: bool
) -> tuple[list[str], list[tuple[str, dict[str, Any]]]]:
    """r's memory.record.query about `WORLD`, every statement run on clickhouse-local: the
    record ids served and the statements sent."""
    ch = _Recording(*_setup(DECISION, kept=kept))

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return READER

    async def fence(*_a: Any) -> past_time.Fence:
        return past_time.Fence()

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(past_time, "_fence", fence)
    monkeypatch.setattr(past_time_records, "get_client", lambda: ch)
    monkeypatch.setattr(record_query, "_default_client", lambda: ch)
    instants = resolve_instants(as_of=WORLD, now=datetime(2026, 2, 1, tzinfo=UTC))
    assert instants is not None
    query = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=DECISION)
    out = await past_time_records.query_at(query, instants)
    return [r.record_id for r in out.rows], ch.sent


async def test_a_world_time_read_beside_an_unread_kept_record_sends_what_it_would_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when p's kept record decides the key for r: r is served nothing and the read
    sends the history start in place of the head and field-state reads, so both the answer
    and the statements tell r that a record it cannot read stands at the key."""
    with_kept = await _query_at(monkeypatch, kept=True)
    without = await _query_at(monkeypatch, kept=False)
    assert with_kept == without
    assert with_kept[0] == [SHARED]
