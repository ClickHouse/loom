"""`memory.record.write`'s `if_record_version`: checked against the key's active record the
caller is served, so a record it is not served reads as none."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
from pydantic import ValidationError as ModelError

from server.core import pg
from server.core.errors import PreconditionFailedError
from server.core.naming import shadow_of, target_of
from server.memory.api.models_records import MemoryRecordWriteInput
from server.memory.app import records
from server.memory.domain import labels as rules
from server.memory.store.records import ActiveRecord


def _input(**overrides: Any) -> MemoryRecordWriteInput:
    values: dict[str, Any] = {
        "org": "acme",
        "namespace": "notes",
        "schema_name": "contact",
        "memory_key": "k",
        "fields": {"name": {"value": "Ada"}},
        **overrides,
    }
    return MemoryRecordWriteInput(**values)


@pytest.mark.parametrize("version", ["absent", "0", "1735000000000000000"])
def test_the_model_takes_absent_and_a_decimal_version(version: str) -> None:
    assert _input(if_record_version=version).if_record_version == version


@pytest.mark.parametrize("version", ["", "Absent", "-1", "1.5", "0x10", "1" * 21])
def test_the_model_refuses_any_other_version(version: str) -> None:
    with pytest.raises(ModelError):
        _input(if_record_version=version)


def test_no_version_writes_unconditionally() -> None:
    records._check_record_version(_input(), None)
    records._check_record_version(_input(), 7)


def _active(namespace: str, version: int, set_id: int = 0) -> ActiveRecord:
    return ActiveRecord(
        "11111111-1111-1111-1111-111111111111",
        None,
        "{}",
        None,  # type: ignore[arg-type]
        namespace=namespace,
        version=version,
        label_set_id=set_id,
    )


def _refusal(served: ActiveRecord | None, sent: str) -> dict[str, Any]:
    with pytest.raises(PreconditionFailedError) as refused:
        records._check_record_version(
            _input(if_record_version=sent), None if served is None else served.version
        )
    return {"message": refused.value.message, **refused.value.extra}


def test_a_hidden_only_key_answers_as_an_absent_one() -> None:
    from server.core.label_scope import LabelScope

    hidden = _active("notes~derived", 9, set_id=5)
    pair = rules.pair_of([hidden], LabelScope(targets=("notes",)))
    assert pair.served is None
    assert _refusal(pair.served, "9") == _refusal(None, "9")
    assert _refusal(None, "9")["current_version"] == ""
    records._check_record_version(_input(if_record_version="absent"), None)


def test_a_stale_version_names_the_served_one() -> None:
    body = _refusal(_active("notes", 12), "9")
    assert body["current_version"] == "12"
    assert "current_version='12'" in body["message"]
    records._check_record_version(_input(if_record_version="12"), 12)


async def test_a_capped_shadow_serves_the_active_record_its_request_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the key's active records are read without the entries a shadow record
    carries: in a shadow whose label sets the loader could not read whole, a record is
    judged by the entries the request holds, so one the request reads would be judged
    unread and a write against it would answer as over none. The store answers the
    columns the statement names alone."""
    from server.core import label_scope
    from server.memory.app import labels

    held = "notes#1"
    stored = {
        "namespace": "notes~derived",
        "rid": "11111111-1111-1111-1111-111111111111",
        "mid": None,
        "record_json": "{}",
        "created_at": None,
        "version": 9,
        "input_namespaces": [held],
        "label_set_id": 5,
        "reach_removed": [],
    }

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return [{c: v for c, v in stored.items() if re.search(rf"\b{c}\b", sql)}]

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        admit = label_scope.AdmitContext(allowed=frozenset({held}))
        return label_scope.LabelScope(
            targets=targets, capped=frozenset({"notes~derived"}), admit=admit
        )

    monkeypatch.setattr(label_scope, "_loader", loader)
    pair = await labels.record_pair("acme", "notes", "contact", "k", ch=_CH())
    assert pair.served is not None and pair.served.input_namespaces == (held,)
    stored["input_namespaces"] = [held, "other#1"]
    pair = await labels.record_pair("acme", "notes", "contact", "k", ch=_CH())
    assert pair.served is None and len(pair.hidden) == 1


class _Records:
    """loom.memory_records as the ClickHouse record write reads and writes it: an insert
    lands, a supersede closes the key's active records under one name, and the read of
    the active records yields once it has read them, so a writer that holds no lock is
    overtaken between its read and its insert."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def active(
        self, org: str, namespace: str, schema: str, key: str, **_kw: Any
    ) -> list[ActiveRecord]:
        names = (target_of(namespace), shadow_of(target_of(namespace)))
        newest: dict[str, dict[str, Any]] = {}
        for r in self.rows:
            if (r["org"], r["schema_name"], r["memory_key"], r["status"]) != (
                org,
                schema,
                key,
                "active",
            ) or r["namespace"] not in names:
                continue
            if r["namespace"] not in newest or r["version"] > newest[r["namespace"]]["version"]:
                newest[r["namespace"]] = r
        await asyncio.sleep(0)
        return [
            ActiveRecord(
                r["record_id"],
                None,
                r["record_json"],
                r["created_at"],
                namespace=r["namespace"],
                version=r["version"],
            )
            for r in newest.values()
        ]

    async def supersede(self, org: str, namespace: str, schema: str, key: str, **_kw: Any) -> None:
        for r in self.rows:
            if (r["org"], r["namespace"], r["schema_name"], r["memory_key"]) == (
                org,
                namespace,
                schema,
                key,
            ):
                r["status"] = "superseded"

    async def insert(self, table: str, rows: list[dict[str, Any]], **_kw: Any) -> None:
        if table == "loom.memory_records":
            self.rows.extend(dict(r) for r in rows)

    def active_records(self) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["status"] == "active"]


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> _Records:
    """The ClickHouse record write over `_Records`, with the key's record lock taken
    through the lock table every replica shares."""
    from server.core import label_scope
    from server.memory.store import records as records_store
    from tests.unit.test_memory_key_write_lock import FakeKeeper, _locks

    table = _Records()

    async def active_schema(*_a: Any) -> tuple[str, list[Any], dict[str, Any], str]:
        field = {"field_name": "name", "field_type": "string", "enum_values": []}
        return "11111111-1111-1111-1111-111111111111", [field], {"name": field}, ""

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(records, "_active_schema", active_schema)
    monkeypatch.setattr(records, "_check_record_fields", lambda *_a: None)
    monkeypatch.setattr(records, "get_client", lambda: table)
    monkeypatch.setattr(records, "supersede_active_record", table.supersede)
    monkeypatch.setattr(records_store, "active_records_of_key", table.active)
    _locks(FakeKeeper(), monkeypatch)
    return table


async def test_two_writers_sending_the_same_version_cannot_both_pass(table: _Records) -> None:
    """Fails when two conditional writes that read the same active record both pass the
    check: each would supersede it and store its own, and the second would overwrite the
    first's change unseen."""
    written = await asyncio.gather(
        *(
            records.write_record(
                _input(fields={"name": {"value": name}}, if_record_version="absent")
            )
            for name in ("Ada", "Grace")
        ),
        return_exceptions=True,
    )
    refused = [w for w in written if isinstance(w, PreconditionFailedError)]
    assert len(refused) == 1 and len(written) == 2
    (stored,) = table.active_records()
    assert refused[0].extra["current_version"] == str(stored["version"])


async def test_unconditional_writes_each_land_over_the_last(table: _Records) -> None:
    for name in ("Ada", "Grace"):
        await records.write_record(_input(fields={"name": {"value": name}}))
    assert len(table.active_records()) == 1 and len(table.rows) == 2


@pytest.mark.parametrize("sent", ["9", "absent", "12"])
async def test_under_postgres_the_version_is_checked_in_the_commit(
    monkeypatch: pytest.MonkeyPatch, sent: str
) -> None:
    """Fails when the Postgres record write leaves `if_record_version` unchecked against
    the head its transaction reads under the key's record lock: a write that sent a
    version the key moved past would replace the newer record."""
    from datetime import datetime

    from server.memory.app import record_publish
    from server.memory.store import pg_records

    committed: list[Any] = []

    async def write(build: Any, **_kw: Any) -> tuple[None, Any, bool]:
        head = {
            "version": 12,
            "record_id": "22222222-2222-2222-2222-222222222222",
            "memory_id": None,
            "record_json": "{}",
            "created_at": datetime(2030, 1, 1),
        }
        written = build(pg_records.Prior(head, []), 13)
        committed.append(written)
        return None, written, False

    async def sent_held(*_a: Any, **_kw: Any) -> None:
        return None

    async def active_schema(*_a: Any) -> tuple[str, list[Any], dict[str, Any], str]:
        field = {"field_name": "name", "field_type": "string", "enum_values": []}
        return "11111111-1111-1111-1111-111111111111", [field], {"name": field}, ""

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(records, "_active_schema", active_schema)
    monkeypatch.setattr(records, "_check_record_fields", lambda *_a: None)
    monkeypatch.setattr(pg_records, "write", write)
    monkeypatch.setattr(record_publish, "send_held", sent_held)
    if sent != "12":
        with pytest.raises(PreconditionFailedError) as refused:
            await records.write_record(_input(if_record_version=sent))
        assert refused.value.extra["current_version"] == "12"
        assert committed == []
        return
    await records.write_record(_input(if_record_version=sent))
    assert len(committed) == 1
