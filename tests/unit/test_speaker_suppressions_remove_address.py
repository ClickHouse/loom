"""`speaker_suppressions.remove_address`: the next version of a keep-out entry without one
`added_sha256` hash, every other column carried as `entry` read it, written through
`governed_write` against that row, so exactly one widening record names the hash and the
guard counts nothing. A limited entry left holding no address ends in the same version.
A whole-entry Remove is written against the row it read in the same way, and each next
version is stamped past the row's own."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from server.core import governance_journal
from server.core.governance_journal import Change
from server.erasure.store import speaker_suppressions as store
from server.knowledge.app.removal_audit import address_sha256

ORG = "acme"
NS = "eng"
BY = "human:dana@acme.com"
KEPT = address_sha256("wiki:page:1")
ALSO = address_sha256("wiki:page:2")
UNIT = address_sha256("chat:thread:3")
HELD = governance_journal._held


def _read(**kw: Any) -> dict[str, Any]:
    """An active entry as `entry` reads it: every column it selects, no identity."""
    return {
        "entry_id": "sx_0123456789ab",
        "erasure_id": "3f1c2b7e-0d4e-4c55-9a7b-2f1e8c0d9a11",
        "reference": "REQ-1",
        "email_sha256": ["e" * 64],
        "slack_id_sha256": [],
        "name_sha256": ["n" * 64],
        "title_token_sha256": [],
        "retitled_sha256": [],
        "selected": {},
        "kept_titles": [],
        "retitle_later": 0,
        "state": "active",
        "created_at": "2026-12-03 10:12:00.000",
        "uid_sha256": ["u" * 64],
        "added_sha256": [KEPT, ALSO],
        "form_sha256": ["f" * 64],
        "unit_sha256": [UNIT],
        "limited": 0,
        "decision_reach": [NS],
        "include_naming_decisions": 1,
        "counts": json.dumps({"emails": 1, "slack_user_ids": 0, "speaker_names": 1}),
        "version": 1_700_000_000_000_000_000,
        **kw,
    }


class Client:
    def __init__(self) -> None:
        self.inserted: list[dict[str, Any]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        assert table == store.TABLE
        self.inserted += rows


class Records:
    def __init__(self) -> None:
        self.changes: list[Change] = []

    async def record(self, changes: Any, *, pg_conn: Any = None) -> list[str]:
        changes = [changes] if isinstance(changes, Change) else list(changes)
        for c in changes:
            governance_journal.canonical(c.body)
        self.changes += changes
        return [c.record_id for c in changes]

    def effects(self) -> list[str]:
        return [c.effect for c in self.changes]


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch, strict_guard: None) -> Records:
    """The records `governed_write` files, compared against the row the caller passes."""
    fake = Records()
    monkeypatch.setattr(governance_journal, "record", fake.record)
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    monkeypatch.setattr(governance_journal, "_held", HELD)
    monkeypatch.setattr(governance_journal, "_actor", lambda: BY)

    async def no_read(*_: Any) -> Any:
        raise AssertionError("the stored row is the one the caller read")

    monkeypatch.setattr(governance_journal, "stored_rows", no_read)
    return fake


def _fields(change: Change) -> Any:
    (row,) = change.body["rows"]
    return row["fields"]


async def test_one_hash_goes_and_every_other_column_is_carried(records: Records) -> None:
    read = _read()
    client = Client()
    await store.remove_address(ORG, NS, read, KEPT, by=BY, ch=client)  # type: ignore[arg-type]
    (new,) = client.inserted
    assert new["added_sha256"] == [ALSO] and new["version"] > read["version"]
    carried = read.keys() - {"added_sha256", "erasure_id", "version"}
    assert {c: new[c] for c in carried} == {c: read[c] for c in carried}
    assert str(new["erasure_id"]) == read["erasure_id"]
    assert (new["org"], new["namespace"], new["state"]) == (ORG, NS, "active")
    assert "removed_by" not in new
    assert records.effects() == ["widening"]
    assert _fields(records.changes[0]) == {"added_sha256": {"removed": [KEPT]}}
    assert governance_journal.bypasses() == []


async def test_a_limited_entry_left_holding_no_address_ends(records: Records) -> None:
    read = _read(added_sha256=[KEPT], unit_sha256=[], limited=1)
    client = Client()
    await store.remove_address(ORG, NS, read, KEPT, by=BY, ch=client)  # type: ignore[arg-type]
    (new,) = client.inserted
    assert (new["added_sha256"], new["state"], new["removed_by"]) == ([], "removed", BY)
    assert new["removed_at"] is not None
    assert records.effects() == ["widening"]
    assert _fields(records.changes[0]) == {
        "state": {"old": "active", "new": "removed"},
        "added_sha256": {"removed": [KEPT]},
    }
    assert governance_journal.bypasses() == []


async def test_a_limited_entry_that_still_keeps_the_persons_words_out_stays(
    records: Records,
) -> None:
    read = _read(added_sha256=[KEPT], unit_sha256=[UNIT], limited=1)
    client = Client()
    await store.remove_address(ORG, NS, read, KEPT, by=BY, ch=client)  # type: ignore[arg-type]
    (new,) = client.inserted
    assert (new["added_sha256"], new["state"]) == ([], "active")


async def test_a_whole_entry_remove_is_compared_against_the_row_it_read(
    records: Records,
) -> None:
    read = _read()
    client = Client()
    await store.mark_removed(ORG, NS, read, by=BY, ch=client)  # type: ignore[arg-type]
    (new,) = client.inserted
    assert (new["added_sha256"], new["state"], new["removed_by"]) == ([KEPT, ALSO], "removed", BY)
    assert records.effects() == ["widening"]
    assert _fields(records.changes[0]) == {"state": {"old": "active", "new": "removed"}}
    assert governance_journal.bypasses() == []


@pytest.mark.parametrize("remove", ["remove_address", "mark_removed"])
async def test_a_row_written_by_a_server_whose_clock_is_ahead_is_still_replaced(
    records: Records, remove: str
) -> None:
    """Under FINAL the higher version wins: a version built on a server whose clock is
    behind the writer's is the row's own plus one, never a lower one that loses."""
    read = _read(version=time.time_ns() + 3_600 * 10**9)
    client = Client()
    if remove == "remove_address":
        await store.remove_address(ORG, NS, read, KEPT, by=BY, ch=client)  # type: ignore[arg-type]
    else:
        await store.mark_removed(ORG, NS, read, by=BY, ch=client)  # type: ignore[arg-type]
    (new,) = client.inserted
    assert new["version"] == read["version"] + 1
