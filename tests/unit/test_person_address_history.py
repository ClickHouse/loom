"""`loom.person_address_history`: each provisioning write records the addresses its user
row names before and after it, hashed and never in clear, keeping the first time each was
seen; the guard's read answers the (org, hash) pairs a row holds in one statement; and a
process with no recorder wired writes no user."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import scim
from server.erasure.domain.person_hash import person_hash
from server.knowledge.store import person_addresses
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.schema_ddl import column_names

pytestmark = pytest.mark.address_history

FIRST = datetime(2025, 1, 2, tzinfo=UTC)


def test_the_rows_carry_every_column_of_the_table() -> None:
    assert list(person_addresses.COLUMNS) == column_names("person_address_history")


async def test_a_record_keeps_the_first_sighting_and_holds_hashes_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = person_hash("acme", "email", "kim@example.com")
    ch = RecordingCH().on("min(first_seen_at)", [{"address_sha256": seen, "first": FIRST}])
    ch.install(monkeypatch)
    assert await person_addresses.record("acme", ["kim@example.com", "lee@example.com", " "], "p")
    (read,) = ch.statements("FROM loom.person_address_history")
    assert read.params["org"] == "acme" and read.params["source"] == "p"
    rows = {r["address_sha256"]: r for r in ch.inserted("person_address_history")}
    assert set(rows) == {seen, person_hash("acme", "email", "lee@example.com")}
    for row in rows.values():
        assert list(row) == list(person_addresses.COLUMNS)
        assert "example.com" not in repr(row)
    assert rows[seen]["first_seen_at"] == FIRST
    other = rows[person_hash("acme", "email", "lee@example.com")]
    assert other["first_seen_at"] == other["last_seen_at"] > FIRST


async def test_nothing_to_record_sends_no_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().install(monkeypatch)
    assert await person_addresses.record("acme", ["", "  "], "p") == 0
    assert await person_addresses.held([]) == set()
    assert ch.calls == []


async def test_the_read_answers_the_pairs_a_row_holds_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on(
        "FROM loom.person_address_history", [{"org": "", "address_sha256": "b" * 64}]
    )
    ch.install(monkeypatch)
    wanted = [("acme", "a" * 64), ("", "b" * 64), ("acme", "a" * 64)]
    assert await person_addresses.held(wanted) == {("", "b" * 64)}
    (read,) = ch.statements()
    assert read.params["pairs"] == [("", "b" * 64), ("acme", "a" * 64)]
    assert "FINAL" not in read.sql  # every version of a key holds the same pair


def _user(email: str, **row: Any) -> dict[str, Any]:
    return {
        "id": scim.user_id(email),
        "user_name": email,
        "email": email,
        "emails": "[]",
        "addresses": [],
        "work_addresses": [],
        "active": 1,
        "deleted": 0,
        "subjects": [],
        "created_at": FIRST,
        "updated_at": FIRST,
        **row,
    }


@pytest.fixture
def clickhouse_only(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    ch = RecordingCH(strict=False).on("max(version)", [{"v": 7}])
    ch.install(monkeypatch, "server.auth.scim")
    return ch


async def test_a_provisioning_write_records_every_address_before_and_after_it_first(
    clickhouse_only: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[tuple[str, list[str], str, int]] = []

    async def record(org: str, addresses: Any, source: str) -> int:
        recorded.append((org, list(addresses), source, len(clickhouse_only.inserted("scim_users"))))
        return len(addresses)

    monkeypatch.setattr(person_addresses, "record", record)
    row = _user(
        "kim@example.com",
        addresses=["kim.old@example.com"],
        emails='[{"value": "Kim+Desk@Example.com", "type": "work"}]',
    )
    await scim._write(row)
    ((org, addresses, source, written_before),) = recorded
    assert org == "" and source == person_addresses.PROVISIONING
    # The address the write drops stays known; the history comes before the row.
    assert addresses == ["kim+desk@example.com", "kim.old@example.com", "kim@example.com"]
    assert written_before == 0 and clickhouse_only.inserted("scim_users")


async def test_a_process_with_no_recorder_writes_no_user(
    clickhouse_only: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scim, "_recorder", None)
    with pytest.raises(RuntimeError, match="no address recorder"):
        await scim._write(_user("kim@example.com"))
    assert clickhouse_only.inserted("scim_users") == []
