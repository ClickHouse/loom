"""The governance journal's record format (server/core/governance_journal_store.py): each
record is a signed note of five lines, chained by the hash of the note before; the values
of personal keys are sealed under the data key of the append's month, which opening never
creates; and a standard signed-note verifier (tests/fixtures/signed_note.py) checks a
genesis, an outbox record and a rotation signed by two keys."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import struct
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import audit_keys
from server.core import governance_journal as journal
from server.core import governance_journal_store as journal_store
from server.core.governance_journal_store import (
    DataKeyDestroyed,
    JournalReadOnly,
    Pending,
    parse_note,
)
from tests.fixtures import signed_note
from tests.fixtures.governance import (
    DEPLOYMENT,
    AuditKeyRing,
    Clock,
    MemoryJournalStore,
    genesis_pending,
    journal_env,
    outbox_row,
    rotation_pending,
)

ROOT = Path(__file__).resolve().parents[2]
APRIL = datetime(2026, 4, 2, 10, 0, 0, 123456, tzinfo=UTC)
MARCH = datetime(2026, 3, 30, 8, 0, tzinfo=UTC)


@pytest.fixture
def ring(monkeypatch: pytest.MonkeyPatch) -> AuditKeyRing:
    return journal_env(monkeypatch)


def _records(st: MemoryJournalStore) -> list[journal_store.StoredRecord]:
    async def go() -> list[journal_store.StoredRecord]:
        return [r async for r in st.read()]

    return asyncio.run(go())


def test_a_note_is_five_lines_a_blank_line_and_the_signature_byte_for_byte(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    Clock(APRIL).install(monkeypatch)
    st = MemoryJournalStore()
    genesis = genesis_pending(ring)
    asyncio.run(st.append([genesis]))

    record = {
        "actor": "",
        "agent": "-",
        "body": genesis.record["body"],
        "change_id": "",
        "committed_at": "1970-01-01T00:00:00.000000Z",
        "config_generation": "",
        "effect": "restrictive",
        "filed_on": "deployment",
        "kind": "genesis",
        "namespace": "",
        "org": "",
        "record_id": journal_store.genesis_id(),
        "session_id": "-",
        "user_id": "-",
    }
    record_json = json.dumps(record, sort_keys=True, separators=(",", ":"))
    text = (
        f"loom/governance-journal/{DEPLOYMENT}\n"
        "seq 1\n"
        f"prev {base64.b64encode(bytes(32)).decode()}\n"
        "appended_at 2026-04-02T10:00:00.123456Z\n"
        f"record {record_json}\n"
    )
    key = ring.keys["ak-1"]
    blob = struct.pack(">I", audit_keys.key_hash(key.public_key)) + ring.private["ak-1"].sign(
        text.encode()
    )
    note = text + "\n" + f"\u2014 loom.audit {base64.b64encode(blob).decode()}\n"
    header = "first-seq 1\ncommitted-max 1970-01-01T00:00:00.000000Z\n\n"
    assert st.objects[f"seq/{1:020d}"] == f"{header}{note}".encode()
    assert st.objects[f"id/{journal_store.genesis_id()}"] == b"1"
    assert f"control/{1:020d}-{1:020d}" in st.objects


def test_record_one_chains_from_zero_and_each_next_from_the_hash_before(
    ring: AuditKeyRing,
) -> None:
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    asyncio.run(st.append([Pending.from_row(outbox_row(MARCH)) for _ in range(3)]))
    records = _records(st)
    assert parse_note(records[0].note.decode()).prev == bytes(32)
    assert f"prev {base64.b64encode(bytes(32)).decode()}\n" in records[0].note.decode()
    for before, after in zip(records, records[1:], strict=False):
        assert parse_note(after.note.decode()).prev == hashlib.sha256(before.note).digest()
    assert [r.seq for r in records] == [1, 2, 3, 4]


def test_sealing_round_trips_and_binds_the_record_id() -> None:
    key = bytes(range(32))
    record = {"record_id": "r-1", "actor": "alice@example.com", "body": {"user_id": "u-7"}}
    sealed = journal_store.seal_record(record, key=key, period="2026-04")
    assert sealed["actor"].startswith("s1:2026-04:")
    assert sealed["body"]["user_id"].startswith("s1:2026-04:")
    assert "alice" not in json.dumps(sealed)
    assert journal_store.open_record(sealed, {"2026-04": key}) == record
    moved = {**sealed, "record_id": "r-2"}
    with pytest.raises(ValueError, match="r-2"):
        journal_store.open_record(moved, {"2026-04": key})


def test_a_record_is_sealed_under_its_append_month_and_creates_no_other_key(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock(APRIL).install(monkeypatch)
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    clock.at = APRIL
    asyncio.run(st.append([Pending.from_row(outbox_row(MARCH))]))
    record = _records(st)[1]
    assert json.loads(record.body)["actor"].startswith("s1:2026-04:")
    assert sorted(k for k in st.objects if k.startswith("keys/")) == ["keys/data/2026-04"]


def test_a_destroyed_month_key_raises_and_opening_creates_none(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock(datetime(2026, 3, 5, tzinfo=UTC)).install(monkeypatch)
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    asyncio.run(st.append([Pending.from_row(outbox_row(MARCH))]))
    clock.at = APRIL
    record = _records(st)[1]
    assert asyncio.run(journal_store.open_body(st, record))["actor"] == "alice@example.com"

    asyncio.run(st.destroy_data_key("2026-03"))
    with pytest.raises(DataKeyDestroyed) as raised:
        asyncio.run(journal_store.open_body(st, record))
    assert raised.value.period == "2026-03"
    assert asyncio.run(st.existing_data_key("2026-03")) is None
    assert "keys/data/2026-03" not in st.objects
    with pytest.raises(JournalReadOnly):
        asyncio.run(st.twin(read_only=True).data_key_for_seal("2026-04"))


def test_an_absent_value_stays_as_it_is() -> None:
    record = {
        "record_id": "r-1",
        "actor": "",
        "user_id": "-",
        "body": {"members": [], "selected": {}, "owner": None},
    }
    assert journal_store.seal_record(record, key=bytes(32), period="2026-04") == record


def _keep_out_body() -> dict[str, Any]:
    """A keep-out entry's row record, as the governed write of `loom.speaker_suppressions`
    files it: the row's columns under the row field."""
    row = {
        "entry_id": "e-1",
        "user_id": "u-9",
        "email_sha256": ["a" * 64],
        "slack_id_sha256": ["b" * 64],
        "name_sha256": ["c" * 64],
        "title_token_sha256": ["d" * 64],
        "uid_sha256": ["e" * 64],
        "form_sha256": ["f" * 64, "1" * 64],
        "selected": {"email": ["2" * 64]},
        "added_sha256": ["3" * 64],
        "unit_sha256": ["4" * 64],
        "retitled_sha256": ["5" * 64],
        "kept_titles": ["6" * 64],
        "removed_by": "admin@example.com",
    }
    return {"rows": [{"key": {"entry_id": "e-1"}, "fields": {"": {"row": row}}}]}


def test_a_keep_out_entry_seals_its_person_hashes_and_keeps_address_hashes_plain(
    ring: AuditKeyRing,
) -> None:
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    body = _keep_out_body()
    row = outbox_row(MARCH, body=body, kind="loom.speaker_suppressions")
    asyncio.run(st.append([Pending.from_row(row)]))
    stored = _records(st)[1]
    sealed_row = json.loads(stored.body)["body"]["rows"][0]["fields"][""]["row"]
    for key in (
        "email_sha256",
        "slack_id_sha256",
        "name_sha256",
        "title_token_sha256",
        "uid_sha256",
        "form_sha256",
        "selected",
        "user_id",
        "removed_by",
    ):
        assert re.fullmatch(r"s1:\d{4}-\d{2}:[A-Za-z0-9_=-]+", sealed_row[key]), key
    for digit in "abcdef12":
        assert (digit * 64).encode() not in stored.note
    for key in ("added_sha256", "unit_sha256", "retitled_sha256", "kept_titles"):
        assert sealed_row[key] == body["rows"][0]["fields"][""]["row"][key]
    opened = asyncio.run(journal_store.open_body(st, stored))
    assert opened["body"] == body
    asyncio.run(st.destroy_data_key(asyncio.run(st.data_key_periods())[0]))
    with pytest.raises(DataKeyDestroyed):
        asyncio.run(journal_store.open_body(st, stored))


_COLUMN = re.compile(r"^\s*`(\w+)` (\S+)", re.M)


def person_columns_unclassified(schema: str) -> list[str]:
    """The `*_sha256` and Map columns of `loom.speaker_suppressions` in neither
    SEALED_KEYS nor PLAIN_ADDRESS_KEYS."""
    start = schema.index("CREATE TABLE IF NOT EXISTS loom.speaker_suppressions")
    table = schema[start : schema.index("ENGINE", start)]
    found = [
        name
        for name, kind in _COLUMN.findall(table)
        if name.endswith("_sha256") or kind.startswith("Map(")
    ]
    known = journal.SEALED_KEYS | journal.PLAIN_ADDRESS_KEYS
    return [name for name in found if name not in known]


def test_every_person_column_of_a_keep_out_entry_is_sealed_or_named_plain() -> None:
    assert not journal.SEALED_KEYS & journal.PLAIN_ADDRESS_KEYS
    schema = (ROOT / "schemas" / "schema.sql").read_text(encoding="utf-8")
    missing = person_columns_unclassified(schema)
    assert not missing, (
        f"classify {missing} in governance_journal.SEALED_KEYS (a person's) or "
        "PLAIN_ADDRESS_KEYS (a document's or an item's address)"
    )
    grown = schema.replace(
        "    `limited` UInt8 DEFAULT 0\n",
        "    `limited` UInt8 DEFAULT 0,\n    `x_sha256` Array(String)\n",
        1,
    )
    assert person_columns_unclassified(grown) == ["x_sha256"]


def test_a_standard_verifier_checks_genesis_records_and_a_two_key_rotation(
    ring: AuditKeyRing,
) -> None:
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    asyncio.run(st.append([Pending.from_row(outbox_row(MARCH))]))
    ring.add("ak-2", activate=False)
    asyncio.run(st.append([rotation_pending(ring, "ak-1", "ak-2")], kids=["ak-1", "ak-2"]))
    ring.active_kid = "ak-2"
    asyncio.run(st.append([Pending.from_row(outbox_row(MARCH))]))
    genesis, record, rotation, after = (r.note.decode() for r in _records(st))
    assert signed_note.verify(genesis, ring.vkey("ak-1"))
    assert signed_note.verify(record, ring.vkey("ak-1"))
    assert signed_note.verify(rotation, ring.vkey("ak-1"))
    assert signed_note.verify(rotation, ring.vkey("ak-2"))
    assert signed_note.verify(after, ring.vkey("ak-2"))
    assert not signed_note.verify(after, ring.vkey("ak-1"))
    tampered = record.replace('"namespace":"team"', '"namespace":"tean"')
    assert not signed_note.verify(tampered, ring.vkey("ak-1"))
