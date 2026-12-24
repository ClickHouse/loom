"""The org identity source's statements: the reads that decide what a turn, an erasure or
a retirement writes run past every committed write, every write is committed before it
returns, and a retirement stops after the page its budget runs out on."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.ch import sequential_reads_active
from server.core.ch_writes import committed_insert_settings
from server.knowledge.app import identity_stream
from server.knowledge.app import org_identity as app
from server.knowledge.domain.org_identity import ACTIVE, ERASED, REMOVED, address_hash
from server.knowledge.store import group_members as group_store
from server.knowledge.store import org_identity as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.schema_ddl import columns

AT = datetime(2026, 3, 4, 10, 0, tzinfo=UTC)
EARLIER = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)


class SeenCH(RecordingCH):
    """Records, with each statement, whether it read past every committed write, and the
    settings each insert was sent with."""

    def __init__(self) -> None:
        super().__init__()
        self.sequential: list[tuple[str, bool]] = []
        self.insert_settings: list[tuple[str, dict[str, Any] | None]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sequential.append((sql, sequential_reads_active()))
        return await super().query_all(sql, params, **kw)

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: Any = None, **kw: Any
    ) -> None:
        self.insert_settings.append((table, settings))
        await super().insert(table, rows, settings, **kw)


def test_every_write_is_a_whole_row() -> None:
    """FINAL serves a key's newest row whole: a write that left out a column would serve
    its default over what a turn wrote. The version alone takes its time-based default."""
    assert [*store.PEOPLE_COLUMNS, "version"] == list(columns("org_identity_people"))
    assert [*store.GROUP_COLUMNS, "version"] == list(columns("org_identity_groups"))


async def test_the_erased_read_is_final_and_sequential() -> None:
    ch = SeenCH().on("FROM loom.org_identity_people", [{"address_sha256": "h1"}])
    assert await store.erased("acme", ["h1", "h2", "h1"], ch=ch) == {"h1"}
    [(sql, sequential)] = ch.sequential
    assert sequential and "FINAL" in sql
    [read] = ch.statements("org_identity_people")
    assert read.params["hashes"] == ["h1", "h2"] and read.params["erased"] == ERASED


async def test_no_hash_reads_nothing() -> None:
    ch = SeenCH()
    assert await store.erased("acme", [], ch=ch) == set()
    assert await store.people_of("acme", [], ch=ch) == {}
    assert ch.calls == []


async def test_the_people_and_group_writes_are_committed() -> None:
    ch = SeenCH()
    await store.insert_people([{"org": "acme", "address_sha256": "h1", "state": ACTIVE}], ch=ch)
    await store.insert_groups([{"org": "acme", "group_id": "g-1"}], ch=ch)
    await store.insert_people([], ch=ch)
    assert ch.insert_settings == [
        (store.PEOPLE, committed_insert_settings()),
        (store.GROUPS, committed_insert_settings()),
    ]


async def test_a_membership_write_is_committed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def governed(_table: str, _rows: Any, write: Any) -> None:
        await write()

    monkeypatch.setattr(group_store.governance_journal, "governed_write", governed)
    ch = SeenCH()
    key = identity_stream.GroupKey("acme", "", "org-identity", "org-identity")
    await group_store.insert(
        [group_store.membership_row(key, "g-1", ["ann@example.com"], AT, 1)], ch=ch
    )
    assert ch.insert_settings == [(group_store.GROUPS, committed_insert_settings())]


async def test_the_members_naming_read_is_final_and_sequential() -> None:
    ch = SeenCH().on("FROM loom.knowledge_group_members", [])
    await store.members_naming("acme", ["ann@example.com"], ch=ch)
    [(sql, sequential)] = ch.sequential
    assert sequential and "FINAL" in sql


def _pages(count: int, size: int) -> list[list[str]]:
    return [[f"g{p}-{i}" for i in range(size)] for p in range(count)]


@pytest.mark.parametrize(("spent_after", "written_pages"), [(1, 1), (2, 2), (None, 3)])
async def test_a_group_retirement_stops_after_the_page_its_budget_runs_out_on(
    monkeypatch: pytest.MonkeyPatch, spent_after: int | None, written_pages: int
) -> None:
    pages = _pages(3, 2) + [[]]
    monkeypatch.setattr(identity_stream, "RETIRE_PAGE", 2)
    monkeypatch.setattr(identity_stream.store, "older_than", AsyncMock(side_effect=pages))
    monkeypatch.setattr(identity_stream.store, "version_for", AsyncMock(return_value=7))
    insert = AsyncMock()
    monkeypatch.setattr(identity_stream.store, "insert", insert)
    calls = 0

    def spent() -> bool:
        nonlocal calls
        calls += 1
        return spent_after is not None and calls >= spent_after

    key = identity_stream.GroupKey("acme", "", "org-identity", "org-identity")
    assert await identity_stream.retire_keyed(key, before=AT, spent=spent) == 2 * written_pages
    assert insert.await_count == written_pages
    assert all(
        r["deleted"] and r["members"] == [] for c in insert.await_args_list for r in c.args[0]
    )


def _person(sha: str, state: str = ACTIVE, synced_at: datetime = EARLIER) -> dict[str, Any]:
    return {
        "org": "acme",
        "address_sha256": sha,
        "state": state,
        "has_account": False,
        "synced_at": synced_at,
    }


@pytest.mark.parametrize(("spent_after", "written_pages"), [(1, 1), (2, 2), (None, 3)])
async def test_a_people_retirement_stops_after_the_page_its_budget_runs_out_on(
    monkeypatch: pytest.MonkeyPatch, spent_after: int | None, written_pages: int
) -> None:
    pages = [[_person(f"h{p}{i}") for i in range(2)] for p in range(3)] + [[]]
    current = {r["address_sha256"]: r for page in pages for r in page}
    # One person a later turn listed again since the retirement picked them.
    current["h01"] = _person("h01", synced_at=AT)
    monkeypatch.setattr(app, "PAGE", 2)
    monkeypatch.setattr(app.store, "unlisted_groups", AsyncMock(return_value=[]))
    unlisted = AsyncMock(side_effect=pages)
    monkeypatch.setattr(app.store, "unlisted_people", unlisted)
    monkeypatch.setattr(
        app.store, "people_of", AsyncMock(side_effect=lambda _org, hs: {h: current[h] for h in hs})
    )
    insert = AsyncMock()
    monkeypatch.setattr(app.store, "insert_people", insert)
    aliases = AsyncMock(return_value=[])
    monkeypatch.setattr(app.alias_rows, "directory_aliases", aliases)
    calls = 0

    def spent() -> bool:
        nonlocal calls
        calls += 1
        return spent_after is not None and calls >= spent_after

    written = await app.retire("acme", AT, spent=spent)
    rows = [r for c in insert.await_args_list for r in c.args[0]]
    assert written == len(rows) == 2 * written_pages - 1
    assert {r["state"] for r in rows} == {REMOVED} and "h01" not in {
        r["address_sha256"] for r in rows
    }
    # The cursor moves past each page; the aliases wait for a pass that finishes the people.
    assert [c.kwargs["after"] for c in unlisted.await_args_list][1:written_pages] == [
        f"h{p}1" for p in range(written_pages - 1)
    ]
    assert aliases.await_count == (1 if spent_after is None else 0)


async def test_an_alias_whose_person_no_turn_listed_since_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Alias:
        def __init__(self, person: str, address: str) -> None:
            self.person, self.address = person, address

    kept, gone = Alias("ann", "ann@example.com"), Alias("bob", "bob@example.com")
    monkeypatch.setattr(app.store, "unlisted_groups", AsyncMock(return_value=[]))
    monkeypatch.setattr(app.store, "unlisted_people", AsyncMock(return_value=[]))
    monkeypatch.setattr(app.alias_rows, "directory_aliases", AsyncMock(return_value=[kept, gone]))
    listed = {address_hash("acme", "ann@example.com"): _person("x", synced_at=AT)}
    monkeypatch.setattr(app.store, "people_of", AsyncMock(return_value=listed))
    remove = AsyncMock(return_value=1)
    monkeypatch.setattr(app.alias_rows, "remove_unchanged", remove)
    assert await app.retire("acme", AT) == 1
    remove.assert_awaited_once_with("acme", [gone])


def _group(gid: str, synced_at: datetime = EARLIER) -> dict[str, Any]:
    return {
        "org": "acme",
        "group_id": gid,
        "display_name": gid,
        "emails": [f"{gid}@example.com"],
        "member_groups": ["g-0"],
        "complete": 1,
        "synced_at": synced_at,
    }


async def test_a_group_no_turn_listed_since_keeps_no_address_or_held_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a group the directory dropped keeps its addresses, so a source whose
    directory is authoritative keeps matching it, or when one a later turn listed again
    since the retirement picked it is emptied."""
    current = {"g-1": _group("g-1"), "g-2": _group("g-2", synced_at=AT)}
    monkeypatch.setattr(app.store, "unlisted_groups", AsyncMock(side_effect=[["g-1", "g-2"]]))
    monkeypatch.setattr(
        app.store, "groups_of", AsyncMock(side_effect=lambda _org, ids: [current[g] for g in ids])
    )
    insert = AsyncMock()
    monkeypatch.setattr(app.store, "insert_groups", insert)
    monkeypatch.setattr(app.store, "unlisted_people", AsyncMock(return_value=[]))
    monkeypatch.setattr(app.alias_rows, "directory_aliases", AsyncMock(return_value=[]))
    assert await app.retire("acme", AT) == 1
    [rows] = [c.args[0] for c in insert.await_args_list]
    assert rows == [{**_group("g-1"), "emails": [], "member_groups": [], "complete": 0}]


async def test_the_group_retirement_reads_are_final_and_sequential() -> None:
    ch = SeenCH().on("FROM loom.org_identity_groups", [])
    await store.unlisted_groups("acme", AT, after="", limit=10, ch=ch)
    await store.groups_of("acme", ["g-1"], ch=ch)
    assert [sequential and "FINAL" in sql for sql, sequential in ch.sequential] == [True, True]


async def test_an_address_matches_at_most_a_bounded_number_of_groups() -> None:
    ch = SeenCH().on("FROM loom.org_identity_groups", [])
    await store.groups_by_email("acme", ["eng@example.com"], ch=ch)
    [read] = ch.statements("org_identity_groups")
    assert "LIMIT {per:UInt32} BY email" in read.sql
    assert read.params["per"] == store.GROUPS_PER_ADDRESS_MAX
