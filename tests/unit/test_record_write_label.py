"""`memory.record.write` computes its write's label as memory.set does, and stores only what
a record in its namespace can carry: the label's removal entries ride the record and its
field rows, a label that names a namespace or a person refuses the write, and so does, under
the Postgres authority, a removal the writer's memory row at the key does not carry.

A defect this fails on: a bot that read a restricted namespace writes a record whose text
every reader of the namespace is then served."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.core import audit_label, label_scope, pg
from server.core.errors import DerivedFromMirrorError, LabelTooWideError
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of, target_of
from server.memory.api.models_records import MemoryRecordWriteInput, MemoryRecordWriteOutput
from server.memory.app import labels, record_publish, records
from server.memory.domain.labels import LabelSet
from server.memory.store import pg_records
from server.memory.store import records as records_store
from server.memory.store.records import ActiveRecord

ORG = "acme"
NS = "notes"
EVERYONE = "handbook#0:everyone"
PUBLIC = "wiki#2:public"
SCHEMA_ID = "11111111-1111-1111-1111-111111111111"
PRIOR_ID = "22222222-2222-2222-2222-222222222222"
FIELDS = ("name", "email")


def _input(**overrides: Any) -> MemoryRecordWriteInput:
    values: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "schema_name": "contact",
        "memory_key": "k",
        "agent": "helper",
        "fields": {"name": {"value": "Ada"}},
        **overrides,
    }
    return MemoryRecordWriteInput(**values)


def _label(entries: tuple[str, ...] = (), removed: tuple[str, ...] = (), **kw: Any) -> LabelSet:
    return LabelSet(entries, removed, "bot", "agent", **kw)


async def _active_schema(*_a: Any) -> tuple[str, list[Any], dict[str, Any], str]:
    fields = {
        name: {"field_name": name, "field_type": "string", "enum_values": []} for name in FIELDS
    }
    return SCHEMA_ID, list(fields.values()), fields, ""


class _Calls:
    """What the wire handler's collaborators were asked: the label it computed, the
    per-item check's text, the label whose entries it stored and the write it made."""

    def __init__(self, label: LabelSet) -> None:
        self.label = label
        self.items_text: list[str] = []
        self.recorded: list[LabelSet] = []
        self.writes: list[dict[str, Any]] = []


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> _Calls:
    """The wire handler over a label `calls.label` and a write that stores the record with
    the removals it is given."""
    calls = _Calls(_label())

    async def refuse_drawn_from_items(ctx: labels.WriteContext, text: str = "") -> None:
        calls.items_text.append(text)

    async def label_for_write(ctx: labels.WriteContext, declared: labels.Declared) -> LabelSet:
        assert (ctx.org, ctx.target, ctx.op.name) == (ORG, NS, "memory.record.write")
        return calls.label

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        calls.recorded.append(label)

    async def write_record(
        input: MemoryRecordWriteInput, *, label_removals: Any = (), **kw: Any
    ) -> MemoryRecordWriteOutput:
        calls.writes.append({"input": input, "label_removals": tuple(label_removals), **kw})
        out = MemoryRecordWriteOutput(record_id="r1", field_count=1, memory_key="k")
        out._reach_removed = tuple(label_removals)
        return out

    monkeypatch.setattr(labels, "refuse_drawn_from_items", refuse_drawn_from_items)
    monkeypatch.setattr(labels, "label_for_write", label_for_write)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(records, "write_record", write_record)
    return calls


async def test_a_label_of_removals_is_stored_with_the_record_and_answered_checked(
    wire: _Calls,
) -> None:
    wire.label = _label(removed=(EVERYONE,))
    sent = _input()
    out = await records.handle_memory_record_write_op(sent)
    assert wire.items_text == [records.RECORD_FROM_ITEMS_TEXT]
    assert wire.recorded == [wire.label]
    [write] = wire.writes
    assert write["label_removals"] == (EVERYONE,)
    assert (out.label_checked, out.input_namespaces) == (True, [])
    assert (sent._label, sent._stored_removals) == (wire.label, (EVERYONE,))


@pytest.mark.parametrize(
    ("entries", "named"),
    [
        (("vault#1",), ("vault",)),
        (("vault#1", "ledger#4"), ("ledger", "vault")),
        (("user:ada/helper",), ("user:ada/helper",)),
    ],
)
async def test_a_label_that_names_a_namespace_or_a_person_refuses_the_record(
    wire: _Calls, entries: tuple[str, ...], named: tuple[str, ...]
) -> None:
    """Fails when a record is stored in its namespace under a label that names what not
    every reader there reads: each of them would be served it."""
    wire.label = _label(entries=entries, removed=(EVERYONE,))
    with pytest.raises(LabelTooWideError) as refused:
        await records.handle_memory_record_write_op(_input())
    assert (refused.value.extra["cause"], refused.value.extra["limit"]) == ("record", 0)
    assert tuple(refused.value.extra["namespaces"]) == named
    assert all(n in refused.value.message for n in named)
    assert (wire.recorded, wire.writes) == ([], [])


async def test_text_per_item_reads_attribute_is_refused_before_the_label(
    wire: _Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(ctx: labels.WriteContext, text: str = "") -> None:
        raise DerivedFromMirrorError(text, namespaces=())

    monkeypatch.setattr(labels, "refuse_drawn_from_items", refuse)
    with pytest.raises(DerivedFromMirrorError) as refused:
        await records.handle_memory_record_write_op(_input())
    assert refused.value.message == records.RECORD_FROM_ITEMS_TEXT
    assert (wire.recorded, wire.writes) == ([], [])


async def test_a_field_the_server_sets_is_refused_before_the_label(wire: _Calls) -> None:
    from server.core.errors import ValidationError
    from server.memory.domain.record_kinds import KINDS

    hypothesis = KINDS["hypothesis"].schema
    sent = _input(schema_name=hypothesis, fields={"stated_status": {"value": "held"}})
    with pytest.raises(ValidationError):
        await records.handle_memory_record_write_op(sent)
    assert (wire.items_text, wire.writes) == ([], [])


async def test_a_record_the_server_projects_computes_no_label(wire: _Calls) -> None:
    """The record a memory.set_from_messages extraction projects is written in process
    with no label of its own, as that op stores its memories."""
    await records.handle_memory_record_write(_input())
    assert wire.items_text == [] and wire.writes[0]["label_removals"] == ()


def test_the_audit_row_keeps_the_label_fields_and_the_records_label() -> None:
    """Fails when the audit row of a record write leaves out the namespaces only a bot's
    token run read, or the label of the record it stored: the row would be served to a
    reader the record's removals leave out."""
    sent = _input()
    sent._label = _label(removed=(EVERYONE,), token_run_excluded=("vault#1",))
    sent._stored_removals = (EVERYONE,)
    subject = records.record_write_audit_subject(sent, {})
    assert subject["schema_name"] == "contact"
    assert (subject["writer_rule"], subject["label_checked"]) == ("bot", True)
    assert subject["token_run_excluded"] == ["vault#1"]
    [stored] = subject[audit_label.FIELD]
    assert stored["namespace"] == NS and list(stored["reach_removed"]) == [EVERYONE]
    sent._stored_removals = ()
    assert records.record_write_audit_subject(sent, {})[audit_label.FIELD] == []


class _Store:
    """loom.memory_records and loom.memory_record_fields as the ClickHouse record write
    reads and writes them: each insert kept by table, a supersede closing the key's active
    records under one name, and the key's active records read with their removals."""

    def __init__(self) -> None:
        self.inserts: dict[str, list[dict[str, Any]]] = {}

    async def active(
        self, org: str, namespace: str, schema: str, key: str, **_kw: Any
    ) -> list[ActiveRecord]:
        names = (target_of(namespace), shadow_of(target_of(namespace)))
        rows = [
            r
            for r in self.inserts.get("loom.memory_records", [])
            if r["status"] == "active" and r["namespace"] in names and r["memory_key"] == key
        ]
        return [
            ActiveRecord(
                r["record_id"],
                None,
                r["record_json"],
                r["created_at"],
                namespace=r["namespace"],
                version=r["version"],
                reach_removed=tuple(r.get("reach_removed") or ()),
                source_class=r["source_class"],
                writer=(r["identity_agent"], r["user_id"], r["session_id"]),
            )
            for r in rows
        ]

    async def supersede(self, org: str, namespace: str, schema: str, key: str, **_kw: Any) -> None:
        for r in self.inserts.get("loom.memory_records", []):
            if (r["namespace"], r["memory_key"]) == (namespace, key):
                r["status"] = "superseded"

    async def insert(self, table: str, rows: list[dict[str, Any]], **_kw: Any) -> None:
        self.inserts.setdefault(table, []).extend(dict(r) for r in rows)

    async def query_all(self, sql: str, params: Any = None, **_kw: Any) -> list[dict[str, Any]]:
        """No memory row of the writer at the key, and no field row the fold keeps."""
        return []

    def seed(self, record_json: dict[str, Any], removed: tuple[str, ...]) -> None:
        self.inserts.setdefault("loom.memory_records", []).append(
            {
                "record_id": PRIOR_ID,
                "namespace": NS,
                "memory_key": "k",
                "status": "active",
                "record_json": json.dumps(record_json),
                "created_at": datetime(2030, 1, 1),
                "version": 5,
                "reach_removed": list(removed),
                "source_class": "asserted",
                # The write's own writer: a fold keeps no other user's values.
                "identity_agent": "helper",
                "user_id": "-",
                "session_id": "-",
            }
        )

    def active_record(self) -> dict[str, Any]:
        [row] = [r for r in self.inserts["loom.memory_records"] if r["status"] == "active"]
        return row


@pytest.fixture
def ch_store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    """The ClickHouse record write over `_Store`, under a label scope that admits every
    record of the namespace."""
    store = _Store()

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(records, "_active_schema", _active_schema)
    monkeypatch.setattr(records, "_check_record_fields", lambda *_a: None)
    monkeypatch.setattr(records, "get_client", lambda: store)
    monkeypatch.setattr(records, "supersede_active_record", store.supersede)
    monkeypatch.setattr(records_store, "active_records_of_key", store.active)
    return store


async def test_on_clickhouse_the_label_removals_ride_the_record_and_its_fields(
    ch_store: _Store,
) -> None:
    """Fails when the removals of the write's own label are left off the record: a reader
    for whom one of them lapsed would be served it."""
    out = await records.write_record(_input(), label_removals=(EVERYONE, EVERYONE))
    record = ch_store.active_record()
    assert record["reach_removed"] == [EVERYONE]
    fields = ch_store.inserts["loom.memory_record_fields"]
    assert [f["reach_removed"] for f in fields] == [[EVERYONE]]
    assert out._reach_removed == (EVERYONE,)


@pytest.mark.parametrize(
    ("sent", "carried"),
    [
        # The email is kept from the record superseded: its removal comes with it.
        ({"name": {"value": "Ada"}}, (EVERYONE, PUBLIC)),
        # Every value is the write's own: nothing of that record is kept.
        ({"name": {"value": "Grace"}, "email": {"value": "g@x"}}, (EVERYONE,)),
    ],
)
async def test_on_clickhouse_a_fold_that_keeps_a_value_keeps_its_removals(
    ch_store: _Store, sent: dict[str, Any], carried: tuple[str, ...]
) -> None:
    """Fails when a record that keeps a value of the record it folds onto leaves that
    record's removals behind: the kept value would reach a reader they leave out."""
    ch_store.seed({"name": "Ada", "email": "a@x"}, (PUBLIC,))
    out = await records.write_record(_input(fields=sent), label_removals=(EVERYONE,))
    assert out.superseded_record_id == PRIOR_ID
    assert tuple(ch_store.active_record()["reach_removed"]) == carried
    assert ch_store.inserts.get("loom.memory_record_conflicts", []) == []


def _under_postgres(monkeypatch: pytest.MonkeyPatch, own: dict[str, Any]) -> list[Any]:
    """Postgres record writes of a key with no head, whose writer's memory row carries the
    label `own`; what each commits."""
    committed: list[Any] = []

    async def write(build: Any, **_kw: Any) -> tuple[None, Any, bool]:
        written = build(None, 13, {**label_scope.head_defaults(), **own})
        committed.append(written)
        return None, written, False

    async def write_anonymous(written: Any) -> None:
        committed.append(written)

    async def sent_held(*_a: Any, **_kw: Any) -> None:
        return None

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(records, "_active_schema", _active_schema)
    monkeypatch.setattr(records, "_check_record_fields", lambda *_a: None)
    monkeypatch.setattr(pg_records, "write", write)
    monkeypatch.setattr(pg_records, "write_anonymous", write_anonymous)
    monkeypatch.setattr(record_publish, "send_held", sent_held)
    return committed


@pytest.mark.parametrize("memory_key", ["k", ""])
async def test_under_postgres_a_removal_the_writers_row_lacks_is_refused(
    monkeypatch: pytest.MonkeyPatch, memory_key: str
) -> None:
    """Fails when a Postgres record is stored with a removal its writer's memory row does
    not carry: every read of the head judges it by that row, and the record relabel sends
    it again with that row's label, so the removal would not stay with the record."""
    committed = _under_postgres(monkeypatch, {})
    with pytest.raises(LabelTooWideError) as refused:
        await records.write_record(_input(memory_key=memory_key), label_removals=(EVERYONE,))
    assert (refused.value.extra["cause"], refused.value.extra["limit"]) == ("record", 0)
    assert refused.value.extra["namespaces"] == ["handbook"]
    assert committed == []


async def test_under_postgres_a_removal_the_writers_row_carries_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    committed = _under_postgres(monkeypatch, {"reach_removed": [EVERYONE]})
    out = await records.write_record(_input(), label_removals=(EVERYONE,))
    [written] = committed
    assert list(written.label["reach_removed"]) == [EVERYONE]
    assert out._reach_removed == (EVERYONE,)


def test_the_refusal_lists_the_names_it_carries_and_counts_the_rest() -> None:
    names = [f"ns{i:03d}" for i in range(70)]
    refused = labels.not_carried("names: {names}", names, cause="record")
    assert refused.extra["namespaces"] == names[:64]
    assert refused.message.endswith("ns063 and 6 more")
