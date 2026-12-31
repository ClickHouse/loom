"""Derived record identity: canonicalisation per field kind,
a stable key, parity with the stored record, and no repair of missing identity. A kind's
record is its writer's own, restated whole, and an experiment record keeps its assessment
id while its result and evidence do. A record carries the removals of its writer's memory
row, so a reader that row's removal leaves out reads no version of it, and while it is its
key's active record it is judged by that row too, so a removal the row takes after the
record was written hides it as well."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.memory.domain.record_identity import canonical_record_key, canonical_value, is_name_like
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view


def test_name_like_fields_agree_across_articles_possessives_case_and_separators() -> None:
    assert (
        is_name_like("name") and is_name_like("vendor_name") and not is_name_like("invoice_number")
    )
    variants = ["The Vendor's Name", "vendor name", "Vendor-Name", "  vendor_name ", "Véndor Name"]
    assert {canonical_value("name", v) for v in variants} == {"VENDOR_NAME"}


def test_other_fields_squash_to_alphanumerics_and_keep_digits() -> None:
    assert {
        canonical_value("invoice_number", v)
        for v in ["INV-2024/001", "inv 2024 001", "inv_2024_001"]
    } == {"inv2024001"}
    assert canonical_value("run", "run-1") != canonical_value("run", "run-2"), "digits survive"
    assert canonical_value("amount", 12.0) == "12" and canonical_value("amount", 12.5) == "125"
    assert canonical_value("tags", ["b", "A"]) == "a|b", "lists sort"
    assert canonical_value("x", None) == "" and canonical_value("x", "   ") == ""


def test_an_integer_of_any_size_has_a_canonical_value() -> None:
    """Fails when the canonical value of an integer goes through a float: one past a
    float's range raises there, where a text field stores its digits. An integer is keyed
    by its digits, the value every integer a float holds had, and one of more digits than
    Python writes as decimal text by its hexadecimal form, which no field stores."""
    past = 10**400
    assert canonical_value("n", past) == str(past) == canonical_value("n", -past)
    assert canonical_record_key("s", {"n": past}) == canonical_record_key("s", {"n": str(past)})
    longer = 10 ** (sys.get_int_max_str_digits() + 700)
    assert canonical_value("n", longer) == hex(longer)
    for value, text in [
        (5, "5"),
        (5.0, "5"),
        (-0.0, "0"),
        (2.5, "25"),
        (True, "true"),
        (2**53 + 1, "9007199254740993"),
        (1e22, "10000000000000000000000"),
        (float("inf"), "inf"),
        (float("nan"), "nan"),
    ]:
        assert canonical_value("n", value) == text, value


def test_key_is_stable_prefixed_and_order_free() -> None:
    k1 = canonical_record_key(
        "invoice", {"invoice_number": "INV-2024/001", "vendor_name": "The Vendor's Name"}
    )
    k2 = canonical_record_key(
        "invoice", {"vendor_name": "vendor name", "invoice_number": "inv 2024 001"}
    )
    assert k1 == k2 and k1.startswith("invoice:") and len(k1) == len("invoice:") + 16
    assert (
        canonical_record_key(
            "receipt", {"invoice_number": "INV-2024/001", "vendor_name": "vendor name"}
        )
        != k1
    )


def test_empty_identity_is_rejected_not_repaired() -> None:
    with pytest.raises(ValueError):
        canonical_record_key("invoice", {"invoice_number": ""})
    with pytest.raises(ValueError):
        canonical_record_key("invoice", {"invoice_number": None})


def test_a_key_with_latin_letters_or_digits_is_unchanged() -> None:
    # Pinned: a stored record is found again only under the key it was written with.
    assert (
        canonical_record_key(
            "invoice", {"invoice_number": "INV-2024/001", "vendor_name": "The Vendor's Name"}
        )
        == "invoice:bef11f75f1b36a62"
    )
    assert canonical_value("scenario", "Выбор БД v2") == "v2", "the Latin form wins when it exists"
    # The documented limit: any a-z or 0-9 is the whole key, whatever else the value says.
    assert canonical_value("scenario", "30 дней") == canonical_value("scenario", "30 часов")


def test_text_without_latin_letters_keys_on_its_own_script() -> None:
    scenarios = ["Срок хранения журналов", "原始记录保留多久", "مدة الاحتفاظ بالسجلات", "किताब"]
    keys = [canonical_record_key("decision", {"scenario": s}) for s in scenarios]
    assert len(set(keys)) == len(scenarios), "each script gives its own key"
    assert keys == [canonical_record_key("decision", {"scenario": s}) for s in scenarios]
    assert canonical_value("scenario", "СРОК  хранения!") == canonical_value(
        "scenario", "срок хранения"
    ), "case, spacing and punctuation do not count"
    assert canonical_value("scenario", "किताब") == "किताब", "an Indic vowel sign stays"
    assert canonical_value("scenario", "보존") == "보존", "Hangul stays composed"
    assert canonical_value("scenario", "原始记录") != canonical_value("scenario", "原始纪录")
    for a, b in [("かぎ", "かき"), ("ไม่", "ไม้"), ("क्या", "कया"), ("كَتَبَ", "كتب")]:
        assert canonical_value("scenario", a) != canonical_value("scenario", b), "a mark counts"


def test_punctuation_alone_has_no_key() -> None:
    assert canonical_value("scenario", "?! … —") == ""
    assert canonical_value("scenario", "€$") == ""
    with pytest.raises(ValueError):
        canonical_record_key("decision", {"scenario": "?! … —"})


# --- handler: a caller-less write lands on the derived key and supersedes ----


class _CH:
    def __init__(self, row_removals: tuple[str, ...] = ()) -> None:
        self.executes: list[dict[str, Any]] = []
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        # The removals of the writer's memory row at the key: no row when there are none.
        self.row_removals = row_removals
        self.row_reads: list[list[tuple[str, ...]]] = []

    async def execute(self, sql, params=None):
        self.executes.append(params or {})

    async def insert(self, table, rows, settings=None):
        self.inserts.append((table, rows))

    async def query_one(self, sql, params=None):
        return None  # no active record for the key: nothing to fold onto

    async def query_all(self, sql, params=None):
        """The label head of the writer's memory row at the key (`keys`), or the key's
        active records under each name: `query_one`'s, under the target."""
        if "keys" in params:
            self.row_reads.append(params["keys"])
            return [self._label_head(*k) for k in params["keys"] if self.row_removals]
        row = await self.query_one(sql, params)
        if row is None:
            return []
        return [{**row, "namespace": params["names"][0], "version": 1}]

    def _label_head(self, org, namespace, agent, user_id, session_id, key):
        """The row as `label_heads_by_identity_keys` reads it, deleted rows included."""
        return {
            "org": org,
            "namespace": namespace,
            "agent": agent,
            "user_id": user_id,
            "session_id": session_id,
            "memory_key": key,
            "version": 1,
            "input_namespaces": [],
            "label_set_id": 0,
            "reach_removed": list(self.row_removals),
            "sensitivity": "",
            "tombstoned_at": None,
        }


def _write(
    fields: dict[str, dict[str, Any]],
    memory_key: str = "",
    removals: tuple[str, ...] = (),
    schema_name: str = "invoice",
) -> tuple[Any, _CH]:
    """memory.record.write of `fields` under the schema `schema_name`, or the record
    write of a writer whose row carries `removals`."""
    from server.memory.api.models_records import MemoryRecordWriteInput
    from server.memory.app import records as h

    ch = _CH()

    async def schema_by_name(org, ns, name):
        return {"schema_id": "11111111-1111-1111-1111-111111111111", "status": "active"}

    async def schema_fields(org, ns, schema):
        return [
            {
                "field_name": "invoice_number",
                "field_type": "string",
                "required": True,
                "identity": True,
                "enum_values": [],
            },
            {
                "field_name": "vendor_name",
                "field_type": "string",
                "required": False,
                "identity": True,
                "enum_values": [],
            },
            {
                "field_name": "total",
                "field_type": "number",
                "required": False,
                "identity": False,
                "enum_values": [],
            },
        ]

    inp = MemoryRecordWriteInput(
        org="o",
        namespace="n",
        schema_name=schema_name,
        memory_key=memory_key,
        fields={k: v for k, v in fields.items()},
    )
    with (
        patch.object(h, "_schema_by_name", new=schema_by_name),
        patch.object(h, "_schema_fields", new=schema_fields),
        patch.object(h, "get_client", return_value=ch),
    ):
        if removals:
            out = asyncio.run(h.write_record(inp, removals=removals))
        else:
            out = asyncio.run(h.handle_memory_record_write(inp))
    return out, ch


def test_write_without_key_derives_it_and_supersedes_on_it() -> None:
    out, ch = _write(
        {
            "invoice_number": {"value": "INV-2024/001"},
            "vendor_name": {"value": "The Vendor's Name"},
            "total": {"value": 12.5},
        }
    )
    assert out.key_source == "identity" and out.memory_key.startswith("invoice:")
    assert ch.executes and ch.executes[0]["key"] == out.memory_key, (
        "supersede query runs on the derived key"
    )
    assert (
        ch.inserts[0][0] == "loom.memory_records"
        and ch.inserts[0][1][0]["memory_key"] == out.memory_key
    )
    again, _ = _write(
        {"invoice_number": {"value": "inv 2024 001"}, "vendor_name": {"value": "vendor name"}}
    )
    assert again.memory_key == out.memory_key, (
        "a second extraction of the same invoice lands on the same key"
    )


def test_a_record_carries_the_removals_of_its_writers_row() -> None:
    """Fails when a record whose writer's row carries removals is stored without them, on
    its row or its field rows: a reader the row's removal leaves out would be served the
    record."""
    removed = ("k#3:default_label",)
    _, ch = _write(
        {"invoice_number": {"value": "X"}, "vendor_name": {"value": "Y"}}, removals=removed
    )
    (records, [record]), (fields, rows) = ch.inserts
    assert (records, fields) == ("loom.memory_records", "loom.memory_record_fields")
    assert record["reach_removed"] == list(removed)
    assert len(rows) == 2 and all(r["reach_removed"] == list(removed) for r in rows)


def test_caller_key_wins_and_missing_identity_is_rejected() -> None:
    out, _ = _write(
        {"invoice_number": {"value": "X"}, "vendor_name": {"value": "Y"}}, memory_key="mine"
    )
    assert out.key_source == "caller" and out.memory_key == "mine"
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        _write({"invoice_number": {"value": "X"}, "vendor_name": {"state": "unknown"}})
    assert ei.value.detail["code"] == "MISSING_IDENTITY_FIELD" and ei.value.detail["fields"] == [
        "vendor_name"
    ]


@pytest.mark.parametrize(
    ("schema", "written"),
    [
        pytest.param("invoice", "'invoice'", id="ordinary"),
        pytest.param("on-call's", r"'on-call\x27s'", id="quote"),
        pytest.param("i" * 2_047, "(name not shown)", id="past-the-bound"),
    ],
)
def test_the_missing_identity_refusal_names_the_schema_as_one_quoted_name(
    schema: str, written: str
) -> None:
    """Fails when the refusal of a record whose identity field holds no concrete value
    writes the schema's name outside `quoted_name`: the message holds it whole between
    single quotes with a quote mark written as its escape, or says the name is not
    shown. The fields beside it read as the list the answer's `fields` holds."""
    from fastapi import HTTPException

    fields = {"invoice_number": {"value": "X"}, "vendor_name": {"state": "unknown"}}
    with pytest.raises(HTTPException) as ei:
        _write(fields, schema_name=schema)
    assert ei.value.status_code == 400
    assert ei.value.detail == {
        "code": "MISSING_IDENTITY_FIELD",
        "message": f"identity fields need a concrete value for {written}: ['vendor_name']",
        "fields": ["vendor_name"],
    }


def test_an_identity_value_of_punctuation_alone_is_a_missing_identity() -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        _write({"invoice_number": {"value": "X"}, "vendor_name": {"value": "  "}})
    assert ei.value.status_code == 400 and ei.value.detail["fields"] == ["vendor_name"]
    with pytest.raises(HTTPException) as ei:
        _write({"invoice_number": {"value": "#/-"}, "vendor_name": {"value": "Y"}})
    assert ei.value.detail["code"] == "MISSING_IDENTITY_FIELD"
    assert ei.value.detail["fields"] == ["invoice_number"]
    # A combining mark or a spacing vowel sign alone has no letter or digit to key on.
    for marks in ["\u0301", "ा"]:
        with pytest.raises(HTTPException) as ei:
            _write({"invoice_number": {"value": marks}, "vendor_name": {"value": "Y"}})
        assert ei.value.status_code == 400 and ei.value.detail["fields"] == ["invoice_number"]
    out, _ = _write({"invoice_number": {"value": "٣٤٥"}, "vendor_name": {"value": "Вектор"}})
    other, _ = _write({"invoice_number": {"value": "счёт"}, "vendor_name": {"value": "Вектор"}})
    assert out.key_source == "identity" and out.memory_key.startswith("invoice:")
    assert other.memory_key != out.memory_key


# --- a kind's record is its writer's own, restated whole ----------------------------------


# When each held record was written.
WRITTEN = datetime(2026, 12, 14, 9, 30, 0)


class _KindCH(_CH):
    """Holds each writer's active record at the key, by (agent, user_id, session_id), all
    written at WRITTEN."""

    def __init__(
        self,
        records: dict[tuple[str, str, str], dict[str, Any]],
        row_removals: tuple[str, ...] = (),
    ) -> None:
        super().__init__(row_removals)
        self.records = records
        self.reads: list[dict[str, Any]] = []

    async def query_one(self, sql, params=None):
        p = params or {}
        self.reads.append(p)
        if "agent" not in p:  # key-wide: the newest record of any writer
            writer = next(iter(self.records), None)
        else:
            writer = (p["agent"], p["user_id"], p["session_id"])
        found = self.records.get(writer) if writer else None
        if found is None or writer is None:
            return None
        return {
            "rid": "rec-0",
            "mid": None,
            "record_json": json.dumps(found),
            "created_at": WRITTEN,
            "identity_agent": writer[0],
            "user_id": writer[1],
            "session_id": writer[2],
        }


def _kind_write(
    schema: str, agent: str, fields: dict[str, Any], ch: _KindCH, fields_of: list[str]
) -> Any:
    from server.memory.api.models_records import MemoryRecordWriteInput
    from server.memory.app import records as h

    async def schema_by_name(org, ns, name):
        return {"schema_id": "11111111-1111-1111-1111-111111111111", "status": "active"}

    async def schema_fields(org, ns, sid):
        return [
            {"field_name": n, "field_type": "string", "required": False, "enum_values": []}
            for n in fields_of
        ]

    inp = MemoryRecordWriteInput(
        org="o",
        namespace="n",
        schema_name=schema,
        memory_key="hyp:x",
        agent=agent,
        fields={k: {"value": v} if v else {"state": "absent"} for k, v in fields.items()},
    )
    with (
        patch.object(h, "_schema_by_name", new=schema_by_name),
        patch.object(h, "_schema_fields", new=schema_fields),
        patch.object(h, "get_client", return_value=ch),
    ):
        return asyncio.run(h.handle_memory_record_write(inp))


HYP_FIELDS = ["name", "claim", "rationale", "stated_status"]
STATED = ["stated_status", "stated_at", "stated_by"]


def test_a_kind_record_never_carries_another_identitys_fields() -> None:
    a = {"name": "x", "claim": "A's claim", "rationale": "A's reason", "stated_status": "refuted"}
    ch = _KindCH({("agent-a", "-", "-"): a})
    out = _kind_write("hypothesis", "agent-b", {"name": "x", "claim": "B's claim"}, ch, HYP_FIELDS)
    # B's write read and closed only B's records, of which there were none.
    assert ch.reads[0]["agent"] == "agent-b" and out.superseded_record_id == ""
    assert ch.executes[0]["agent"] == "agent-b"
    stored = ch.inserts[0][1][0]
    assert (stored["identity_agent"], stored["record_json"]) == (
        "agent-b",
        '{"claim": "B\'s claim", "name": "x"}',
    )


def test_a_re_record_clears_an_emptied_field() -> None:
    mine = {"name": "x", "claim": "c", "rationale": "old reason", "stated_status": "open"}
    ch = _KindCH({("agent-a", "-", "-"): mine})
    out = _kind_write(
        "hypothesis", "agent-a", {"name": "x", "claim": "c", "rationale": ""}, ch, HYP_FIELDS
    )
    assert out.superseded_record_id == "rec-0" and out.fold["filled_from_prior"] == []
    stored = json.loads(ch.inserts[0][1][0]["record_json"])
    # The writer's stated status is kept: only hypothesis.record states one.
    assert stored == {"name": "x", "claim": "c", "rationale": None, "stated_status": "open"}


@pytest.mark.parametrize(
    ("stated_at", "kept_at"),
    [
        ("2026-12-14T09:29:12.250000+00:00", "2026-12-14T09:29:12.250000+00:00"),
        # A later time, or one that does not parse, an older build's write could store:
        # kept as the end of the second its record was written, as a status read takes it.
        ("2099-01-01T00:00:00+00:00", "2026-12-14T09:30:00.999999+00:00"),
        ("soon", "2026-12-14T09:30:00.999999+00:00"),
    ],
)
def test_a_record_write_keeps_the_writers_stated_status(stated_at: str, kept_at: str) -> None:
    prior = {"name": "x", "claim": "c", "stated_status": "refuted", "stated_by": "user:maya"}
    ch = _KindCH({("agent-a", "-", "-"): {**prior, "stated_at": stated_at}})
    out = _kind_write(
        "hypothesis", "agent-a", {"name": "x", "claim": "c2"}, ch, [*HYP_FIELDS, *STATED[1:]]
    )
    kept = {"stated_status": "refuted", "stated_at": kept_at, "stated_by": "user:maya"}
    assert out.superseded_record_id == "rec-0"
    stored = json.loads(ch.inserts[0][1][0]["record_json"])
    assert stored == {"name": "x", "claim": "c2", **kept}
    fields = {r["field_name"]: r["value_string"] for r in ch.inserts[1][1]}
    assert {n: fields[n] for n in STATED} == kept


def test_a_record_write_carries_the_removals_of_its_writers_memory_row() -> None:
    """memory.record.write names no removals: on ClickHouse it reads those of its writer's
    memory row at the key and stores them on the record and its field rows, which hold the
    stated status kept from the writer's record. Fails when the record is stored without
    them, which serves that status to the readers the row's removal leaves out."""
    removed = ("k#3:default_label",)
    prior = {"name": "x", "claim": "c", "stated_status": "refuted", "stated_by": "user:maya"}
    ch = _KindCH({("agent-a", "-", "-"): prior}, row_removals=removed)
    _kind_write("hypothesis", "agent-a", {"name": "x", "claim": "c2"}, ch, [*HYP_FIELDS, *STATED])
    assert ch.row_reads == [[("o", "n", "agent-a", "-", "-", "hyp:x")]]
    (records, [record]), (fields, rows) = ch.inserts
    assert (records, fields) == ("loom.memory_records", "loom.memory_record_fields")
    assert json.loads(record["record_json"])["stated_status"] == "refuted"
    assert record["reach_removed"] == list(removed)
    assert {r["field_name"] for r in rows} >= {"claim", "stated_status"}
    assert all(r["reach_removed"] == list(removed) for r in rows)


# A removal a writer's memory row carries, which a reader may not hold.
_REMOVAL = "hr#3:default_label"
# A reader who does not hold `_REMOVAL`.
_LACKING = LabelScope(targets=("n",), unheld={"n": (_REMOVAL,)})


def _writer_row(
    version: int, removals: tuple[str, ...] = (), *, deleted: bool = False
) -> dict[str, Any]:
    """A version of agent-a's memory row at the vendor key, carrying `removals`."""
    return {
        "org": "o",
        "namespace": "n",
        "agent": "agent-a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "vendor:x",
        "value": '"x is a vendor"',
        "version": version,
        "reach_removed": list(removals),
        "sensitivity": "",
        "tombstoned_at": WRITTEN if deleted else None,
    }


def _vendor_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[KeptCH, list[LabelScope]]:
    """`loom.memory` and the record tables, conflicts included, on clickhouse-local under
    the ClickHouse authority, a vendor schema of an identity `name` and a `rating`, and the
    label scope every read takes, `reader[0]`: the plain filter until a test narrows it."""
    from server.memory.app import past_time, past_time_records
    from server.memory.app import records as h

    kept = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_records"),
        ddl("memory_record_versions"),
        view("memory_record_versions_mv"),
        ddl("memory_record_fields"),
        ddl("memory_record_conflicts"),
    )
    reader = [LabelScope(targets=("n",))]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(reader[0], targets=targets)

    async def schema_by_name(org: str, ns: str, name: str) -> dict[str, Any]:
        return {"schema_id": "11111111-1111-1111-1111-111111111111", "status": "active"}

    async def schema_fields(org: str, ns: str, schema: Any) -> list[dict[str, Any]]:
        field = {"field_type": "string", "required": False, "enum_values": []}
        return [
            {**field, "field_name": "name", "identity": True},
            {**field, "field_name": "rating", "identity": False},
        ]

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(h, "_schema_by_name", schema_by_name)
    monkeypatch.setattr(h, "_schema_fields", schema_fields)
    monkeypatch.setattr(past_time, "_fence", no_erasure)
    # Each module that names the client, and the one the stores take by default.
    for module in (h, past_time_records):
        monkeypatch.setattr(module, "get_client", lambda: kept)
    monkeypatch.setattr("server.core.ch.get_client", lambda: kept)
    return kept, reader


async def _rated(rating: str) -> Any:
    """memory.record.write of the vendor key by agent-a, rated `rating`."""
    from server.memory.api.models_records import MemoryRecordWriteInput, RecordFieldInput
    from server.memory.app import records as h

    fields = {"name": RecordFieldInput(value="x"), "rating": RecordFieldInput(value=rating)}
    return await h.handle_memory_record_write(
        MemoryRecordWriteInput(
            org="o",
            namespace="n",
            schema_name="vendor",
            memory_key="vendor:x",
            agent="agent-a",
            fields=fields,
        )
    )


async def _served(*, as_of: datetime | None = None) -> list[str]:
    """The ids memory.record.query serves of the vendor schema, at the world time `as_of`
    when one is given."""
    from server.memory.api.models_records import MemoryRecordQueryInput
    from server.memory.app import records as h

    query = MemoryRecordQueryInput(org="o", namespace="n", schema_name="vendor", as_of=as_of)
    return [r.record_id for r in (await h.handle_memory_record_query(query)).rows]


async def _history(record_ids: list[str]) -> list[tuple[str, str]]:
    """The versions memory.record.history serves of each of `record_ids`: (id, status)
    each, sorted."""
    from server.memory.api.models_records import MemoryRecordHistoryInput
    from server.memory.app import records as h

    return sorted(
        [
            (r.record_id, r.status)
            for rid in record_ids
            for r in (
                await h.handle_memory_record_history(
                    MemoryRecordHistoryInput(org="o", namespace="n", record_id=rid)
                )
            ).rows
        ]
    )


def _writer_reads(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, dict[str, Any]]]:
    """Each statement, with its parameters, that `kept` is sent from here on to read the
    writers of the records a read asks (`record_query.hidden_records`)."""
    sent: list[tuple[str, dict[str, Any]]] = []
    query_all = kept.query_all

    async def recorded(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> list[Any]:
        if "identity_agent AS agent" in sql:
            sent.append((sql, dict(params or {})))
        return await query_all(sql, params, **kw)

    monkeypatch.setattr(kept, "query_all", recorded)
    return sent


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("deleted", [False, True], ids=["live row", "deleted row"])
async def test_a_reader_a_removal_leaves_out_reads_no_version_of_a_record_written_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleted: bool
) -> None:
    """Two memory.record.write calls of one key on ClickHouse, over the writer's memory
    row there, which carries a removal and is live or deleted. Each write reads that row's
    removals and stores them on its record and field rows, and memory.record.query and
    memory.record.history judge each version by its own label columns. Fails when a
    version is stored without the removal, the deleted row's included: a reader who does
    not hold it would read the record."""
    kept, reader = _vendor_records(tmp_path, monkeypatch)
    await kept.insert("loom.memory", [_writer_row(1, (_REMOVAL,), deleted=deleted)])
    first, second = await _rated("4"), await _rated("5")
    assert second.superseded_record_id == first.record_id
    ids = [first.record_id, second.record_id]
    assert await _served() == [second.record_id]
    assert await _history(ids) == sorted(
        [(first.record_id, "active"), (first.record_id, "superseded")]
        + [(second.record_id, "active")]
    )
    reader[0] = _LACKING
    assert await _served() == []
    assert await _history(ids) == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("deleted", [False, True], ids=["live row", "deleted row"])
async def test_a_removal_the_writers_row_takes_after_its_record_hides_the_active_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleted: bool
) -> None:
    """Two memory.record.write calls of one key on ClickHouse over the writer's memory row
    there, which carries no removal, then a newer version of that row, live or deleted,
    that carries one. Neither record stores the removal, yet memory.record.query, at
    present and at a world time, and memory.record.history serve a reader who does not
    hold it nothing of the key's active record: they judge it by its writer's row too, and
    each record query reads the records' writers by the schema and keys of its page, the
    table's sort key. The record the second write superseded is judged by the label it was
    written with, as a closed version is under Postgres, so its history is still served.
    Fails when the active record is judged by its own label alone, which serves it to a
    reader its writer's row now hides until the key's next record write, or when a record
    query reads the writers without the schema or the keys, which reads the namespace's
    or the schema's whole range of records."""
    kept, reader = _vendor_records(tmp_path, monkeypatch)
    await kept.insert("loom.memory", [_writer_row(1)])
    first, second = await _rated("4"), await _rated("5")
    await kept.insert("loom.memory", [_writer_row(2, (_REMOVAL,), deleted=deleted)])
    ids, later = [first.record_id, second.record_id], datetime(2100, 1, 1)
    superseded = [(first.record_id, "active"), (first.record_id, "superseded")]
    assert await _served() == await _served(as_of=later) == [second.record_id]
    assert await _history(ids) == sorted([*superseded, (second.record_id, "active")])
    reader[0] = _LACKING
    sent = _writer_reads(kept, monkeypatch)
    assert await _served() == await _served(as_of=later) == []
    keyed = [(p.get("schemas"), p.get("memory_keys")) for _, p in sent]
    assert keyed == [(["vendor"], ["vendor:x"])] * 2
    for sql, _ in sent:
        assert "schema_name IN {schemas:Array(String)}" in sql
        assert "memory_key IN {memory_keys:Array(String)}" in sql
    assert await _history(ids) == sorted(superseded)


async def test_the_writer_row_check_tests_the_label_for_a_narrowing_scope_and_answers_each_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`record_query.hidden_records` on ClickHouse reads the records' writers, then those
    writers' rows, under any scope. Under a scope that leaves out no row of the namespace
    it answers no record whose writer's row is not `high`. Under one that does it also
    answers the records whose writer's row the scope leaves out, as the caller spelled
    their ids; a record whose writer's row carries no such removal, or whose writer has no
    row, is not answered. Fails when a request that leaves out nothing judges a record by
    a removal it holds, or when an id spelled otherwise than ClickHouse spells it keeps a
    hidden record in the read."""
    from server.memory.store import record_query

    hidden, kept, rowless = (f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in "abc")
    writers = {hidden: "agent-a", kept: "agent-b", rowless: "agent-c"}
    removals = {"agent-a": [_REMOVAL], "agent-b": []}
    sent: list[str] = []

    class _WriterCH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            sent.append(sql)
            if "FROM loom.memory_records" in sql:
                judged = {"by_label": True}
                return [
                    _writer_row(1) | judged | {"rid": r, "agent": a} for r, a in writers.items()
                ]
            return [
                _writer_row(1, tuple(removals[k[2]])) | {"agent": k[2]}
                for k in params["keys"]
                if k[2] in removals
            ]

    reader = [LabelScope(targets=("n",))]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(reader[0], targets=targets)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    spelled = [hidden.upper(), hidden.replace("-", "")]
    asked = [*spelled, kept, rowless]
    client: Any = _WriterCH()
    assert await record_query.hidden_records("o", "n", asked, ch=client) == set()
    assert len(sent) == 2
    reader[0] = _LACKING
    assert await record_query.hidden_records("o", "n", asked, ch=client) == set(spelled)
    assert len(sent) == 4


def test_a_stated_status_is_kept_only_from_the_writers_own_record() -> None:
    other = {"name": "x", "claim": "c", "stated_status": "refuted", "stated_by": "user:maya"}
    ch = _KindCH({("agent-a", "-", "-"): other})
    _kind_write("hypothesis", "agent-b", {"name": "x", "claim": "c"}, ch, [*HYP_FIELDS, *STATED])
    assert json.loads(ch.inserts[0][1][0]["record_json"]) == {"name": "x", "claim": "c"}


@pytest.mark.parametrize("named", STATED)
def test_memory_record_write_refuses_a_hypothesis_records_stated_status(named: str) -> None:
    from server.core.errors import ValidationError

    ch = _KindCH({})
    fields = {"name": "x", "claim": "c", named: "2099-01-01T00:00:00+00:00"}
    with pytest.raises(ValidationError) as e:
        _kind_write("hypothesis", "agent-a", fields, ch, [*HYP_FIELDS, *STATED[1:]])
    assert e.value.status_code == 422
    assert (e.value.extra["reason"], e.value.extra["field"]) == ("field_not_allowed", named)
    # Named empty too: the record would restate it.
    with pytest.raises(ValidationError):
        _kind_write("hypothesis", "agent-a", {**fields, named: ""}, ch, HYP_FIELDS)
    assert ch.reads == ch.executes == ch.inserts == []
    # Another schema's field of that name is the caller's.
    out = _kind_write("incident", "agent-a", {named: "2099-01-01"}, ch, [named])
    assert out.record_id and named in ch.inserts[0][1][0]["record_json"]


EXP_FIELDS = ["name", "tried", "result", "evidence_refs", "assessment_id"]
EXP_RECORD = {"name": "x", "tried": "replay", "result": "p99 80 ms"}


@pytest.mark.parametrize(
    ("fields", "kept"),
    [
        # Another field changed: the same assessment.
        ({**EXP_RECORD, "tried": "replay at 2,000 rps"}, True),
        # Another result, or new evidence behind it: a new assessment.
        ({**EXP_RECORD, "result": "p99 95 ms"}, False),
        ({**EXP_RECORD, "evidence_refs": "run-8"}, False),
    ],
)
def test_an_experiment_record_keeps_its_assessment_while_its_result_does(
    fields: dict[str, Any], kept: bool
) -> None:
    ch = _KindCH({("agent-a", "-", "-"): {**EXP_RECORD, "assessment_id": "a-1"}})
    out = _kind_write("experiment", "agent-a", fields, ch, EXP_FIELDS)
    aid = json.loads(ch.inserts[0][1][0]["record_json"])["assessment_id"]
    # A new one is opaque: no function of the text, which only the record holds.
    assert aid == "a-1" if kept else len(aid) == 32
    assert out._fields["assessment_id"] == aid
    assert {r["field_name"]: r["value_string"] for r in ch.inserts[1][1]}["assessment_id"] == aid


def test_an_experiment_record_with_no_assessment_before_gets_a_new_one() -> None:
    for held in ({}, {("agent-a", "-", "-"): EXP_RECORD}):
        out = _kind_write("experiment", "agent-a", EXP_RECORD, _KindCH(held), EXP_FIELDS)
        assert len(out._fields["assessment_id"]) == 32
    # A schema registered by hand without the field holds none.
    ch = _KindCH({})
    _kind_write("experiment", "agent-a", EXP_RECORD, ch, EXP_FIELDS[:-1])
    assert "assessment_id" not in json.loads(ch.inserts[0][1][0]["record_json"])


def test_memory_record_write_refuses_an_experiments_assessment_id() -> None:
    from server.core.errors import ValidationError

    ch = _KindCH({})
    with pytest.raises(ValidationError) as e:
        _kind_write("experiment", "agent-a", {**EXP_RECORD, "assessment_id": "a-1"}, ch, EXP_FIELDS)
    assert (e.value.extra["reason"], e.value.extra["field"]) == (
        "field_not_allowed",
        "assessment_id",
    )
    assert ch.inserts == []


def test_a_decision_record_still_supersedes_key_wide(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.store.key_write_lock import record_lock_name
    from tests.unit.claims_fake import held_leases

    taken = held_leases(monkeypatch)
    ch = _KindCH({("agent-a", "-", "-"): {"outcome": "rollback"}})
    out = _kind_write("decision", "agent-b", {"outcome": "hotfix"}, ch, ["outcome"])
    assert [lock.name for lock in taken] == [record_lock_name("o", "n", "decision", "hyp:x")]
    assert taken[0].released
    assert "agent" not in ch.reads[0] and "agent" not in ch.executes[0]
    assert out.superseded_record_id == "rec-0"
