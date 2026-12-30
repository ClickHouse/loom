"""The presenter table's statements (server/knowledge/store/presenters.py): one builder
for every column, a person's own rows read FINAL on the sort key, the count of a
source's presenters that a present checks against the cap, and the delete of a removed
source's rows.

A defect these fail on: a row written without the identity tuple or without a column the
table holds, its spaces unsorted or repeated, a written row that reads back otherwise, a
read that takes an older version or another person's row, a count that counts stopped
rows or the caller's own, a write that returns before it commits, and a removal that
leaves the source's rows or deletes another source's. Of a listing: an address read
from a presenter's older listing, a stopped or waiting presenter's, or another source's,
an address repeated or skipped, a presenter list sent or named twice, a dropped address
the new listing still holds, and a presenter set read from another mirror. Of the tally:
a stopped row counted, a stale or future listing counted fresh, or the person presenting
counted beside the others. Of the cleanup: a current listing, one begun since the pass
started, or another source's deleted, or a superseded one left.
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch_params
from server.knowledge.domain.observed import PresenterState, presenter_set_id
from server.knowledge.store import presenters as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl
from tests.unit.schema_ddl import columns

ORG = "acme"
SID = "5d1b7c1e-8f0a-4d63-9a51-0d1f2b3c4d5e"


class _Client:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, Any, Any]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append(("query_all", sql, params))
        return self.rows

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        self.calls.append(("query_one", sql, params))
        return {"n": 7}

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        self.calls.append(("insert", table, (rows, kw)))


def _row() -> store.PresenterRow:
    return store.presenter_row(
        ORG,
        "support",
        SID,
        "reader@example.com",
        connection_id="conn-1",
        consented_at=datetime(2026, 12, 20, tzinfo=UTC),
        notice_version=1,
        version=9,
        opt_in_spaces=["space-b", "space-a", "space-b"],
    )


def test_a_present_s_row_carries_every_column_and_the_identity_tuple() -> None:
    client = _Client()
    asyncio.run(store.write([_row()], ch=client))  # type: ignore[arg-type]
    [(kind, table, (rows, kw))] = client.calls
    assert (kind, table) == ("insert", "loom.knowledge_source_presenters")
    [row] = rows
    assert row["opt_in_spaces"] == ["space-a", "space-b"]
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "reader@example.com", "-")
    assert row["state"] == "presenting" and row["first_listing_state"] == "in_progress"
    assert row["last_complete_listing_at"] == store.NEVER and row["listing_failed_at"] is None
    assert kw["settings"], "a present is read back at once: the insert waits for its commit"


def test_no_row_writes_nothing() -> None:
    client = _Client()
    asyncio.run(store.write([], ch=client))  # type: ignore[arg-type]
    assert client.calls == []


def test_a_person_s_own_rows_are_read_final_by_source_and_person() -> None:
    stored = {
        "namespace": "support",
        "source_id": SID,
        "person": "reader@example.com",
        "connection_id": "conn-1",
        "consented_at": datetime(2026, 12, 20, tzinfo=UTC),
        "notice_version": 1,
        "state": "waiting",
        "version": 9,
        "single_presenter_opt_in": 0,
        "opt_in_spaces": [],
        "first_listing_state": "complete",
        "complete_pass": "p1",
        "last_complete_listing_at": datetime(2026, 12, 20, 8, tzinfo=UTC),
        "listing_failed_at": None,
        "readable_count": 40,
        "held_back_count": 2,
        "listing_requests": 9,
    }
    client = _Client([stored])
    found = asyncio.run(store.own_rows(ORG, [SID], ["reader@example.com"], ch=client))  # type: ignore[arg-type]
    assert found[SID].state == "waiting" and found[SID].complete_pass == "p1"
    assert (found[SID].readable_count, found[SID].held_back_count) == (40, 2)
    assert found[SID].listing_requests == 9
    [(_, sql, params)] = client.calls
    assert f"FROM {store.TABLE} FINAL" in sql and "LIMIT 1 BY source_id" in sql
    assert params == {"org": ORG, "ids": [SID], "persons": ["reader@example.com"]}
    assert asyncio.run(store.own_rows(ORG, [], ["x"], ch=client)) == {}  # type: ignore[arg-type]


def test_the_count_takes_only_others_presenting_or_waiting() -> None:
    client = _Client()
    n = asyncio.run(store.joined_count(ORG, SID, besides="reader@example.com", ch=client))  # type: ignore[arg-type]
    assert n == 7
    [(_, sql, params)] = client.calls
    assert "FINAL" in sql and "person != {besides:String}" in sql
    assert params["joined"] == [PresenterState.PRESENTING, PresenterState.WAITING]
    assert PresenterState.STOPPED not in params["joined"]


def test_the_builder_writes_every_column_of_the_table() -> None:
    """Fails when a column added to the table is left out of the row a present writes:
    its DEFAULT would land over the row read FINAL."""
    table = columns("knowledge_source_presenters", materialized=False)
    assert set(store._columns(_row())) == set(table)


def test_a_written_row_reads_back_whole() -> None:
    listed = datetime(2026, 12, 21, 7, tzinfo=UTC)
    row = dataclasses.replace(
        _row(),
        state=PresenterState.WAITING.value,
        single_presenter_opt_in=True,
        first_listing_state="complete",
        complete_pass="pass-7",
        last_complete_listing_at=listed,
        listing_failed_at=datetime(2026, 12, 20, 7, tzinfo=UTC),
        listing_requests=12,
    )
    ch = RecordingCH()
    asyncio.run(store.write([row], ch=ch))  # type: ignore[arg-type]
    [stored] = ch.inserted(store.TABLE)
    ch.on(f"FROM {store.TABLE} FINAL", [stored])
    found = asyncio.run(store.own_rows(ORG, [SID], [row.person], ch=ch))  # type: ignore[arg-type]
    assert found == {SID: row}


def test_a_removed_source_s_rows_are_deleted_on_its_key() -> None:
    """Fails when a removed source's presenters, or the listings their accounts sent, are
    left behind."""
    ch = RecordingCH()
    asyncio.run(store.delete_of_source(ORG, SID, ch=ch))  # type: ignore[arg-type]
    deleted = ch.statements(kind="execute")
    assert [d.sql.split(" WHERE")[0] for d in deleted] == [
        f"DELETE FROM {store.TABLE}",
        f"DELETE FROM {store.LISTING_TABLE}",
    ]
    for d in deleted:
        assert "org = {org:String}" in d.sql and "source_id = {id:String}" in d.sql
        assert d.params == {"org": ORG, "id": SID}


# -- the listings and the presenter sets ----------------------------------------------

LISTED = datetime(2026, 12, 20, 8, tzinfo=UTC)


def _listing(presenter: str, pass_id: str, address: str, minute: int = 0) -> store.ListingRow:
    return store.ListingRow(
        org=ORG,
        namespace="support",
        source_id=SID,
        presenter=presenter,
        pass_id=pass_id,
        address=address,
        edited_at=datetime(2026, 12, 1, 9, minute, tzinfo=UTC),
        listed_at=LISTED.replace(minute=minute),
    )


def test_a_listing_row_carries_every_column_and_names_its_presenter() -> None:
    """Fails when a column added to the listing table is left out, or a row is written
    without the presenter in its identity tuple, which erasure by person matches."""
    ch = RecordingCH()
    asyncio.run(store.write_listing([_listing("a@example.com", "p1", "kb://x")], ch=ch))  # type: ignore[arg-type]
    [row] = ch.inserted(store.LISTING_TABLE)
    assert set(row) == set(columns("knowledge_presenter_listing", materialized=False))
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "a@example.com", "-")
    asyncio.run(store.write_listing([], ch=ch))  # type: ignore[arg-type]
    assert len(ch.calls) == 1


def test_a_presenter_set_row_carries_every_column_sorted_and_distinct() -> None:
    """Fails when a column added to the sets table is left out, or one set is stored in
    two spellings."""
    ch = RecordingCH()
    sets = {"f" * 32: ["b@example.com", "a@example.com", "b@example.com"]}
    asyncio.run(store.write_sets(ORG, "acl-mirror", sets, at=LISTED, ch=ch))  # type: ignore[arg-type]
    [row] = ch.inserted(store.SETS_TABLE)
    assert set(row) == set(columns("knowledge_presenter_sets", materialized=False))
    assert row["presenters"] == ["a@example.com", "b@example.com"]
    assert (row["org"], row["mirror"], row["set_id"]) == (ORG, "acl-mirror", "f" * 32)


def _inserts(rows: list[store.ListingRow]) -> list[str]:
    def value(row: store.ListingRow) -> str:
        edited = row.edited_at.strftime("%Y-%m-%d %H:%M:%S") if row.edited_at else "2026-01-01"
        return (
            f"('{row.org}', '{row.namespace}', '{row.source_id}', '{row.presenter}', "
            f"'{row.pass_id}', '{row.address}', '{edited}', "
            f"'{row.listed_at.strftime('%Y-%m-%d %H:%M:%S')}')"
        )

    return [
        "INSERT INTO loom.knowledge_presenter_listing (org, namespace, source_id, presenter, "
        "pass_id, address, edited_at, listed_at) VALUES " + ", ".join(value(r) for r in rows)
    ]


def _presenters(*rows: tuple[str, str, str, int]) -> str:
    """The presenter rows of SID, each (person, state, complete_pass, version)."""
    values = ", ".join(
        f"('{ORG}', 'support', '{SID}', '{person}', '{state}', '{pass_id}', {version})"
        for person, state, pass_id, version in rows
    )
    return (
        f"INSERT INTO {store.TABLE} (org, namespace, source_id, person, state, complete_pass, "
        f"version) VALUES {values}"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_current_listings_group_each_address_with_its_presenters(
    tmp_path: Path,
) -> None:
    """Fails when an address is read from a listing that is not its presenter's current
    one (an older pass, an older row version, a stopped or waiting presenter's, another
    source's), one presenter's rows are read apart, an address is repeated or skipped, an
    equal presenter list is held twice, or the presenter who listed it first is not the
    one a new revision is fetched through."""
    presenting, stopped = PresenterState.PRESENTING.value, PresenterState.STOPPED.value
    rows = [
        _listing("b@example.com", "p2", "kb://a", minute=1),
        _listing("a@example.com", "p1", "kb://a", minute=5),
        _listing("a@example.com", "p1", "kb://b", minute=2),
        _listing("b@example.com", "p2", "kb://b", minute=3),
        # An older listing of a, a stopped and a waiting presenter's, and another
        # source's: none is current.
        _listing("a@example.com", "p0", "kb://c"),
        _listing("c@example.com", "p3", "kb://c"),
        _listing("d@example.com", "p4", "kb://c"),
        dataclasses.replace(_listing("a@example.com", "p1", "kb://d"), source_id="other"),
    ]
    ch = KeptCH(
        tmp_path,
        ddl("knowledge_source_presenters"),
        ddl("knowledge_presenter_listing"),
        *_inserts(rows),
        # a's older row pointed at p0; c stopped after listing p3; d waits.
        _presenters(("a@example.com", presenting, "p0", 1)),
        _presenters(
            ("a@example.com", presenting, "p1", 2),
            ("b@example.com", presenting, "p2", 1),
            ("c@example.com", stopped, "p3", 1),
            ("d@example.com", PresenterState.WAITING.value, "p4", 1),
        ),
    )
    found = await store.current_addresses(ORG, SID, ch=ch)  # type: ignore[arg-type]
    both = ("a@example.com", "b@example.com")
    assert [(f.address, f.presenters, f.first) for f in found] == [
        ("kb://a", both, "b@example.com"),
        ("kb://b", both, "a@example.com"),
    ]
    assert found[0].presenters is found[1].presenters
    assert found[0].set_id == found[1].set_id == presenter_set_id(both)
    # The latest edit any current listing gave, read back aware.
    assert found[0].edited_at == datetime(2026, 12, 1, 9, 5, tzinfo=UTC)
    assert await store.current_addresses(ORG, "other", ch=ch) == []  # type: ignore[arg-type]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_addresses_a_presenter_s_new_listing_dropped_are_read_in_order() -> None:
    """Fails when an address the new listing still holds, or another presenter's, is read
    as dropped."""
    rows = [
        _listing("a@example.com", "p1", "kb://a"),
        _listing("a@example.com", "p1", "kb://b"),
        _listing("a@example.com", "p1", "kb://c"),
        _listing("a@example.com", "p2", "kb://b"),
        _listing("b@example.com", "p1", "kb://z"),
    ]
    ch = LocalCH(ddl("knowledge_presenter_listing"), *_inserts(rows))
    dropped = await store.dropped_addresses(
        ORG,
        SID,
        "a@example.com",
        before="p1",
        now="p2",
        limit=10,
        ch=ch,  # type: ignore[arg-type]
    )
    assert dropped == ["kb://a", "kb://c"]
    after = await store.dropped_addresses(
        ORG,
        SID,
        "a@example.com",
        before="p1",
        now="p2",
        after="kb://a",
        limit=10,
        ch=ch,  # type: ignore[arg-type]
    )
    assert after == ["kb://c"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_known_sets_are_read_in_their_mirror_alone() -> None:
    """Fails when a set another mirror holds is taken as interned in this one."""
    one, two = "a" * 32, "b" * 32
    ch = LocalCH(
        ddl("knowledge_presenter_sets"),
        "INSERT INTO loom.knowledge_presenter_sets (org, mirror, set_id, presenters, created_at)"
        f" VALUES ('{ORG}', 'acl-one', '{one}', ['a@example.com'], now64(3)),"
        f" ('{ORG}', 'acl-two', '{two}', ['b@example.com'], now64(3))",
    )
    found = await store.known_sets(ORG, "acl-one", [one, two], ch=ch)  # type: ignore[arg-type]
    assert found == {one}
    assert await store.known_sets(ORG, "acl-one", [], ch=ch) == set()  # type: ignore[arg-type]


def _presenter_rows(*rows: tuple[str, str, str, str, int]) -> str:
    """The presenter rows of SID, each (person, state, complete_pass, when it listed and
    presented, the requests its listing sent)."""
    values = ", ".join(
        f"('{ORG}', 'support', '{SID}', '{person}', '{state}', '{pass_id}', "
        f"'{at}', '{at}', {requests}, 1)"
        for person, state, pass_id, at, requests in rows
    )
    return (
        f"INSERT INTO {store.TABLE} (org, namespace, source_id, person, state, complete_pass, "
        f"last_complete_listing_at, consented_at, listing_requests, version) VALUES {values}"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_tally_counts_a_source_s_presenters_by_state_in_one_read(
    tmp_path: Path,
) -> None:
    presenting, waiting = PresenterState.PRESENTING.value, PresenterState.WAITING.value
    ch = KeptCH(
        tmp_path,
        ddl("knowledge_source_presenters"),
        _presenter_rows(
            ("a@example.com", presenting, "p1", "2026-12-20 08:00:00", 4),
            ("b@example.com", presenting, "p2", "2026-12-19 08:00:00", 30),
            ("c@example.com", presenting, "", "1970-01-01 00:00:00", 0),
            ("d@example.com", waiting, "", "2026-12-20 07:00:00", 0),
            ("e@example.com", waiting, "", "2026-12-20 06:00:00", 0),
            ("f@example.com", PresenterState.STOPPED.value, "p6", "2026-12-20 08:00:00", 90),
        ),
    )
    found = await store.tally(
        ORG,
        SID,
        fresh_from=datetime(2026, 12, 20, 7, tzinfo=UTC),
        now=datetime(2026, 12, 20, 9, tzinfo=UTC),
        ch=ch,  # type: ignore[arg-type]
    )
    assert found == store.Tally(
        presenting=3,
        waiting=2,
        fresh=1,
        in_progress=1,
        listing_requests=30,
        waiting_since=datetime(2026, 12, 20, 6, tzinfo=UTC),
    )
    # The person presenting is left out; nobody waiting has no since.
    besides = await store.tally(
        ORG,
        SID,
        fresh_from=datetime(2026, 12, 20, 7, tzinfo=UTC),
        now=datetime(2026, 12, 20, 7, 30, tzinfo=UTC),
        besides="a@example.com",
        ch=ch,  # type: ignore[arg-type]
    )
    assert (besides.presenting, besides.fresh) == (2, 0)
    other = await store.tally(
        ORG,
        "other",
        fresh_from=LISTED,
        now=LISTED,
        ch=ch,  # type: ignore[arg-type]
    )
    assert other == store.Tally(0, 0, 0, 0, 0, None)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_superseded_listing_is_deleted_and_a_current_one_kept(tmp_path: Path) -> None:
    presenting = PresenterState.PRESENTING.value
    rows = [
        _listing("a@example.com", "p0", "kb://a", minute=1),  # replaced by p1
        _listing("a@example.com", "p1", "kb://a", minute=2),  # current
        _listing("b@example.com", "p9", "kb://b", minute=3),  # failed
        _listing("b@example.com", "p2", "kb://b", minute=4),  # current
        _listing("c@example.com", "p3", "kb://c", minute=5),  # a stopped person's
        _listing("a@example.com", "p4", "kb://a", minute=30),  # begun since the pass
        dataclasses.replace(_listing("a@example.com", "p0", "kb://a"), source_id="other"),
    ]
    ch = KeptCH(
        tmp_path,
        ddl("knowledge_source_presenters"),
        ddl("knowledge_presenter_listing"),
        *_inserts(rows),
        _presenters(
            ("a@example.com", presenting, "p1", 2),
            ("b@example.com", PresenterState.WAITING.value, "p2", 1),
            ("c@example.com", PresenterState.STOPPED.value, "p3", 1),
        ),
    )
    deleted = await store.delete_superseded(
        ORG,
        SID,
        before=LISTED.replace(minute=10),
        ch=ch,  # type: ignore[arg-type]
    )
    assert deleted == 3
    left = await ch.query_all(
        f"SELECT source_id, pass_id FROM {store.LISTING_TABLE} ORDER BY source_id, pass_id"
    )
    assert [(r["source_id"], r["pass_id"]) for r in left] == [
        (SID, "p1"),
        (SID, "p2"),
        (SID, "p4"),
        ("other", "p0"),
    ]


def test_superseded_listings_are_deleted_by_pass_id_in_bounded_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a delete reads another table, which a replicated table refuses as a
    mutation, waits for its mutation, names more pass ids than its bound, or is sent with
    nothing to delete."""
    ch = RecordingCH(strict=False)
    asyncio.run(store.delete_superseded(ORG, SID, before=LISTED, ch=ch))  # type: ignore[arg-type]
    assert ch.statements(kind="execute") == []
    monkeypatch.setattr(store, "PASSES_PER_DELETE", 2)
    ch = RecordingCH()
    ch.on("SELECT DISTINCT pass_id", [{"pass_id": p} for p in ("p1", "p2", "p3")])
    n = asyncio.run(store.delete_superseded(ORG, SID, before=LISTED, ch=ch))  # type: ignore[arg-type]
    deletes = ch.statements(kind="execute")
    assert n == 3 and [d.params["passes"] for d in deletes] == [["p1", "p2"], ["p3"]]
    for d in deletes:
        assert d.sql.startswith(f"DELETE FROM {store.LISTING_TABLE} WHERE")
        assert "SELECT" not in d.sql and "lightweight_deletes_sync = 0" in d.sql
        assert (d.params["org"], d.params["id"]) == (ORG, SID)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_read_names_the_sets_of_its_mirrors_that_hold_the_reader() -> None:
    """Fails when a set that leaves the reader out, or one another mirror holds under the
    same id, is read as naming them."""
    one, two, three = "a" * 32, "b" * 32, "c" * 32
    ch = LocalCH(
        ddl("knowledge_presenter_sets"),
        "INSERT INTO loom.knowledge_presenter_sets (org, mirror, set_id, presenters, created_at)"
        f" VALUES ('{ORG}', 'acl-one', '{one}', ['a@example.com', 'b@example.com'], now64(3)),"
        f" ('{ORG}', 'acl-one', '{two}', ['b@example.com'], now64(3)),"
        f" ('{ORG}', 'acl-two', '{three}', ['a@example.com'], now64(3)),"
        f" ('other', 'acl-one', '{two}', ['a@example.com'], now64(3))",
    )
    found = await store.sets_naming(  # type: ignore[arg-type]
        ORG, ["acl-one"], [one, two, three], ["a@example.com"], ch=ch
    )
    assert found == {("acl-one", one)}
    both = await store.sets_naming(  # type: ignore[arg-type]
        ORG, ["acl-one", "acl-two"], [one, three], ["a@example.com"], ch=ch
    )
    assert both == {("acl-one", one), ("acl-two", three)}


def test_the_set_read_tests_each_set_for_the_reader_and_reads_no_member() -> None:
    """Fails when the read loads a set's members back, reads a set of another org or
    mirror, or reads anything for no mirror, set or spelling."""
    client = _Client([{"mirror": "acl-one", "set_id": "a" * 32}])
    found = asyncio.run(
        store.sets_naming(  # type: ignore[arg-type]
            ORG, ["acl-one", "acl-one"], ["a" * 32, "b" * 32], ["Ann", "ann"], ch=client
        )
    )
    assert found == {("acl-one", "a" * 32)}
    [(_kind, sql, params)] = client.calls
    assert "presenters" not in sql.split("FROM")[0]
    assert "FINAL" in sql and "hasAny(presenters, {spellings:Array(String)})" in sql
    assert params == {
        "org": ORG,
        "mirrors": ["acl-one"],
        "ids": ["a" * 32, "b" * 32],
        "spellings": ["Ann", "ann"],
    }
    for empty in (([], ["a" * 32], ["ann"]), (["acl-one"], [], ["ann"]), (["acl-one"], ["a"], [])):
        assert asyncio.run(store.sets_naming(ORG, *empty, ch=client)) == set()  # type: ignore[arg-type]
    assert len(client.calls) == 1


def test_the_sets_holding_read_cuts_both_lists_to_a_field_each() -> None:
    """Fails when the set ids or the spellings of a dry run are bound whole: past one form
    field's worth ClickHouse refuses the statement ('Field value too long'), and the dry
    run of a source with thousands of distinct presenter sets answers an error."""
    client = _Client([{"set_id": "a" * 32, "named": ["ann@example.com"]}])
    ids = [f"{i:032x}" for i in range(5_000)]
    spellings = [f"person-{i:05d}@example.com" for i in range(3_000)]
    found = asyncio.run(
        store.sets_holding(ORG, "acl-one", ids, spellings, ch=client)  # type: ignore[arg-type]
    )
    assert found == {"a" * 32: {"ann@example.com"}}
    sent = [params for _kind, _sql, params in client.calls]
    id_parts = list(dict.fromkeys(tuple(p["ids"]) for p in sent))
    named_parts = list(dict.fromkeys(tuple(p["spellings"]) for p in sent))
    assert len(id_parts) > 1 and len(named_parts) > 1
    assert len(sent) == len(id_parts) * len(named_parts)
    assert [i for part in id_parts for i in part] == ids
    assert [s for part in named_parts for s in part] == spellings
    for part in (*id_parts, *named_parts):
        assert sum(map(ch_params.rendered_width, part)) <= ch_params.FIELD_BYTES
