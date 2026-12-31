"""The org identity source's statements: the reads that decide what a turn, an erasure or
a retirement writes run past every committed write, every write is committed before it
returns, a user erasure rewrites the rows naming the user a page's members at a time, a
retirement stops after the page its budget runs out on, and a clear retires every group
of an org key past the bound on one source's groups."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import alias_rows
from server.core import ch_params, request_work
from server.core.ch import sequential_reads_active
from server.core.ch_writes import committed_insert_settings
from server.knowledge.app import identity_stream
from server.knowledge.app import org_identity as app
from server.knowledge.domain.group_cap import CAP_GROUP
from server.knowledge.domain.org_identity import (
    ACTIVE,
    DIRECT_SOURCE_ID,
    ERASED,
    ORG_SOURCE_ID,
    REMOVED,
)
from server.knowledge.domain.sources import MIRRORED_ACCESS, GroupEvidence, KnowledgeSource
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


async def test_the_reads_of_the_rows_naming_a_user_are_final_and_sequential() -> None:
    """Fails when a read that decides what a user erasure rewrites misses a committed
    write, or when the page read sends the members of its rows, up to a row's bound each,
    instead of their counts."""
    ch = SeenCH().on("FROM loom.knowledge_group_members", [])
    await store.naming_keys("acme", ["ann@example.com"], after=("", ""), limit=10, ch=ch)
    await store.members_naming("acme", ["ann@example.com"], [(ORG_SOURCE_ID, "g-1")], ch=ch)
    [(page, page_sequential), (whole, whole_sequential)] = ch.sequential
    assert page_sequential and whole_sequential
    assert "FINAL" in page and "ORDER BY source_id, `group`" in page
    assert page.startswith("SELECT source_id, `group`, length(members) AS size ")
    assert "FINAL" in whole and "(source_id, `group`) IN {keys:" in whole


class _Naming:
    """`naming_keys` and `members_naming` over `rows`, recording where each page starts,
    the keys of each run read whole and the rows of each insert."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.pages: list[tuple[str, str]] = []
        self.runs: list[list[tuple[str, str]]] = []
        self.writes: list[list[dict[str, Any]]] = []
        monkeypatch.setattr(app.store, "naming_keys", self.naming_keys)
        monkeypatch.setattr(app.store, "members_naming", self.members_naming)
        monkeypatch.setattr(app.group_store, "version_for", AsyncMock(return_value=9))
        monkeypatch.setattr(app.group_store, "insert", AsyncMock(side_effect=self.writes.append))

    async def naming_keys(
        self, org: str, names: Any, *, after: tuple[str, str], limit: int
    ) -> dict[tuple[str, str], int]:
        self.pages.append(after)
        page = [r for r in self.rows if (r["source_id"], r["group"]) > after][:limit]
        return {(r["source_id"], r["group"]): len(r["members"]) for r in page}

    async def members_naming(
        self, org: str, names: Any, keys: list[tuple[str, str]]
    ) -> list[dict[str, Any]]:
        self.runs.append(list(keys))
        return [r for r in self.rows if (r["source_id"], r["group"]) in keys]


async def test_a_user_erasure_rewrites_every_page_of_the_rows_naming_the_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rewrite stops at a bound on the rows the org's keys hold, which
    beside a replaced directory's groups pass one source's, reads a page twice, or keeps
    the user or drops another member."""
    rows = [
        {
            "org": "acme",
            "namespace": "",
            "source_id": sid,
            "group": f"g-{i}",
            "members": ["ann@example.com", "bob@example.com"],
            "version": 1,
        }
        for sid in sorted((ORG_SOURCE_ID, DIRECT_SOURCE_ID))
        for i in range(3)
    ]
    monkeypatch.setattr(app, "PAGE", 2)
    naming = _Naming(monkeypatch, rows)
    assert await app.rewrite_members("acme", ["Ann@Example.com"]) == 6
    written = [r for write in naming.writes for r in write]
    assert [(r["source_id"], r["group"], r["members"], r["version"]) for r in written] == [
        (r["source_id"], r["group"], ["bob@example.com"], 9) for r in rows
    ]
    assert naming.pages == [("", ""), *((r["source_id"], r["group"]) for r in rows[1::2])]


async def test_a_user_erasure_reads_and_writes_a_page_within_a_pages_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rewrite reads or writes a page of rows whole however many members
    they hold together, so a page of rows that name one member of a large group, up to a
    row's bound each, holds millions of addresses in one read and one insert."""
    rows = [
        {
            "org": "acme",
            "namespace": "",
            "source_id": ORG_SOURCE_ID,
            "group": f"g-{i}",
            "members": ["ann@example.com", *(f"m{n}@example.com" for n in range(size - 1))],
            "version": 1,
        }
        for i, size in enumerate((2, 1, 3, 1))
    ]
    monkeypatch.setattr(app, "IDENTITY_MEMBERS_MAX", 3)
    naming = _Naming(monkeypatch, rows)
    assert await app.rewrite_members("acme", ["ann@example.com"]) == 4
    # Within 3 members: the third row, of 3, would pass it beside the first two, of 2 and 1.
    runs = [["g-0", "g-1"], ["g-2"], ["g-3"]]
    assert naming.pages == [("", "")]
    assert naming.runs == [[(ORG_SOURCE_ID, g) for g in run] for run in runs]
    assert [[r["group"] for r in write] for write in naming.writes] == runs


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
    retired = await identity_stream.retire_keyed(key, before=AT, bound=None, spent=spent)
    assert retired == 2 * written_pages
    assert insert.await_count == written_pages
    assert all(
        r["deleted"] and r["members"] == [] for c in insert.await_args_list for r in c.args[0]
    )


async def test_a_clear_retires_every_org_group_past_one_sources_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a clear stops at the bound on one source's groups, which leaves an org key
    holding more, as it does beside a replaced directory's groups, with live memberships
    that keep admitting through a source declaring the org's evidence after the clear; or
    when a retirement its budget cut answers that it finished, so a removed source's row
    loses the option with groups still live."""
    live = {sid: [f"g-{i}" for i in range(7)] for sid in (ORG_SOURCE_ID, DIRECT_SOURCE_ID)}

    async def older_than(
        org: str, mirror: str, source_id: str, before: datetime, *, limit: int
    ) -> list[str]:
        return live[source_id][:limit]

    async def insert(rows: list[dict[str, Any]]) -> None:
        for r in rows:
            assert r["deleted"]
            live[r["source_id"]].remove(r["group"])

    @asynccontextmanager
    async def designation(org: str) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(identity_stream, "IDENTITY_GROUPS_PER_SOURCE", 3)
    monkeypatch.setattr(identity_stream, "RETIRE_PAGE", 2)
    monkeypatch.setattr(identity_stream.store, "older_than", older_than)
    monkeypatch.setattr(identity_stream.store, "version_for", AsyncMock(return_value=7))
    monkeypatch.setattr(identity_stream.store, "insert", insert)
    monkeypatch.setattr(app, "retire", AsyncMock(return_value=0))
    monkeypatch.setattr(app, "designation_lease", designation)
    monkeypatch.setattr(app, "_designated", AsyncMock(return_value=[]))
    assert not await app._retire_all("acme", spent=lambda: True)
    assert [len(names) for names in live.values()] == [7, 5]
    await app.clear("acme")
    assert live == {ORG_SOURCE_ID: [], DIRECT_SOURCE_ID: []}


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


async def test_an_alias_no_page_proved_since_is_removed_whoever_lists_its_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an alias outlives the turn because some record lists its address, which
    keeps a person whose record no longer lists it holding an address the directory now
    gives someone else, or when one a page of the turn proved is removed."""

    def alias(person: str, proved_at: datetime | None) -> alias_rows.AliasRow:
        naive = None if proved_at is None else proved_at.replace(tzinfo=None)
        return alias_rows.AliasRow(
            "acme", person, f"{person}@example.com", alias_rows.DIRECTORY, "verified", "", naive, 1
        )

    kept, moved, unproved = alias("ann", AT), alias("bob", EARLIER), alias("cal", None)
    monkeypatch.setattr(app.store, "unlisted_groups", AsyncMock(return_value=[]))
    monkeypatch.setattr(app.store, "unlisted_people", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        app.alias_rows, "directory_aliases", AsyncMock(return_value=[kept, moved, unproved])
    )
    people_of = AsyncMock()
    monkeypatch.setattr(app.store, "people_of", people_of)
    remove = AsyncMock(return_value=2)
    monkeypatch.setattr(app.alias_rows, "remove_unchanged", remove)
    assert await app.retire("acme", AT) == 2
    remove.assert_awaited_once_with("acme", [moved, unproved])
    people_of.assert_not_awaited()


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


async def test_the_dry_run_matches_the_named_entries_before_it_cuts() -> None:
    """Fails when the group evidence dry run cuts the entries the copies name before it
    matches them with the directory: a match named less often than the `limit` most named
    entries would be left out of the preview and its count, while the confirm admits it.
    Or when an entry matches the org's over-cap row, which is no group."""
    row = {"entry": "g-1", "gid": "g-1", "how": "id", "items": 3, "matched": 150}
    ch = SeenCH().on("FROM loom.documents", [row])
    for by_email in (False, True):
        found = await store.evidence_matches(
            "acme", "m1", "s1", by_email=by_email, limit=100, ch=ch
        )
        assert found == ([("g-1", "g-1", "id", 3)], 150)
    by_id, trusted = ch.statements("FROM loom.documents")
    for read in (by_id, trusted):
        named, matched = read.sql.split(" INNER JOIN ")
        assert "LIMIT" not in named and "count() OVER () AS matched" in named
        assert matched.endswith("ORDER BY items DESC, entry, gid LIMIT {limit:UInt32}")
        assert read.params["limit"] == 100
        assert "AND `group` != {cap_group:String}" in read.sql
        assert read.params["cap_group"] == CAP_GROUP
    assert "UNION ALL" not in by_id.sql
    assert "LIMIT {per:UInt32} BY entry" in trusted.sql
    assert trusted.params["per"] == store.GROUPS_PER_ADDRESS_MAX
    empty = SeenCH().on("FROM loom.documents", [])
    found = await store.evidence_matches("acme", "m1", "s1", by_email=True, limit=100, ch=empty)
    assert found == ([], 0)


async def test_the_dry_run_lists_its_cut_and_counts_every_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the dry run counts only the groups it lists, so a confirm admits groups
    its preview neither shows nor counts, or reads the member counts of groups past its
    cut. A match whose directory group was retired after the match read is left out."""
    matches = [(f"g-{i:03d}", f"g-{i:03d}", "id", 300 - i) for i in range(100)]
    counts = {(e, gid): (5, 2) for e, gid, _how, _items in matches[1:]}
    found = AsyncMock(return_value=(matches, 250))
    counted = AsyncMock(return_value=counts)
    monkeypatch.setattr(app.store, "evidence_matches", found)
    monkeypatch.setattr(app.store, "evidence_counts", counted)
    monkeypatch.setattr(app, "source_of", AsyncMock(return_value=None))
    monkeypatch.setattr(app.mirrors, "live_mirror", AsyncMock(return_value="m1"))
    src = KnowledgeSource(
        org="acme",
        namespace="docs",
        name="decks",
        kind="mcp",
        source_id="s1",
        access=MIRRORED_ACCESS,
    )
    evidence = GroupEvidence("org", True)
    with request_work.bind(request_work.RequestWork()):
        shown = await app.evidence_preview(src, evidence, limit=100)
    assert found.await_args.kwargs == {"by_email": True, "limit": 100}
    assert counted.await_args.args[3] == [(e, gid) for e, gid, _how, _items in matches]
    assert shown.matched == 250
    assert shown.groups == [app.EvidenceGroup(*m, 5, 2) for m in matches[1:]]
    assert shown.preview_sha256 == app.evidence_hash(src, evidence, None)


# About 200 KB of hashes rendered, and 320-character ids: past what one form field carries.
_HASHES = [f"{i:064x}" for i in range(3000)]
_IDS = [f"group-{i:04d}-" + "x" * 309 for i in range(600)]
_PAIRS = [(f"eng-{i:04d}@example.com", gid) for i, gid in enumerate(_IDS)]


@pytest.mark.parametrize(
    ("read", "key", "values", "sequential"),
    [
        (lambda ch: store.known("acme", _HASHES, ch=ch), "hashes", _HASHES, False),
        (lambda ch: store.people_of("acme", _HASHES, ch=ch), "hashes", _HASHES, True),
        (lambda ch: store.groups_by_email("acme", _IDS, ch=ch), "emails", _IDS, False),
        (lambda ch: store.groups_of("acme", _IDS, ch=ch), "ids", _IDS, True),
        (lambda ch: store.direct_members("acme", _IDS, AT, ch=ch), "groups", _IDS, True),
        (
            lambda ch: store.evidence_counts("acme", "m1", "s1", _PAIRS, ch=ch),
            "pairs",
            _PAIRS,
            False,
        ),
    ],
)
async def test_a_read_by_a_long_list_binds_it_a_field_at_a_time(
    read: Any, key: str, values: list[Any], sequential: bool
) -> None:
    """Fails when a read binds a page's hashes or a turn's group ids whole, which ClickHouse
    refuses past its field limit so the write that needs it never lands, or when a part
    drops or repeats a value or leaves the read's settings."""
    assert not ch_params.fits(values)
    ch = SeenCH().on("SELECT", [])
    await read(ch)
    bound = [s.params for s in ch.calls]
    assert len(bound) > 1
    assert all(ch_params.fits(v) for p in bound for v in p.values() if isinstance(v, list))
    assert [v for p in bound for v in p[key]] == sorted(set(values))
    assert all(on == sequential for _sql, on in ch.sequential)


# A full page's hashes: 1,000 users of 51 addresses each and 50,000 group members, about
# 6.9 MB rendered.
_PAGE_HASHES = [f"{i:064x}" for i in range(101_000)]


async def test_the_keep_out_read_binds_a_pages_hashes_in_one_statement() -> None:
    """Fails when the `erased` read, which runs under the sources lease, binds a page's
    hashes in one parameter, which ClickHouse refuses past its field limit, or splits into
    a statement per field, which holds the lease for a hundred statements."""
    ch = SeenCH().on("SELECT", [])
    assert await store.erased("acme", [*_PAGE_HASHES, _PAGE_HASHES[0]], ch=ch) == set()
    [(sql, sequential)] = ch.sequential
    assert sequential and "FINAL" in sql
    [statement] = ch.calls
    lists = [v for v in statement.params.values() if isinstance(v, list)]
    assert len(lists) > 100 and all(ch_params.fits(v) for v in lists)
    assert [h for part in lists for h in part] == _PAGE_HASHES
    assert statement.params["limit"] == len(_PAGE_HASHES)


# A directory page's addresses: about 190 KB rendered, past what one form field carries.
_ADDRESSES = [f"person-{i:05d}@example.com" for i in range(6000)]


@pytest.mark.parametrize(
    ("read", "name"),
    [
        (lambda ch: alias_rows._held_in_clickhouse(ch, "acme", _ADDRESSES, ["ann"]), "addresses"),
        (lambda ch: alias_rows._accounts_in_clickhouse(ch, "acme", _ADDRESSES), "names"),
        (lambda ch: alias_rows.own("acme", _ADDRESSES, ch=ch), "persons"),
    ],
)
async def test_a_directory_pages_alias_reads_bind_its_addresses_in_one_statement(
    read: Any, name: str
) -> None:
    """Fails when the claim check or the read of a page's persons binds the page's addresses
    in one parameter, which ClickHouse refuses past its field limit, or splits its read
    into more statements than the check counts."""
    ch = SeenCH().on("SELECT", [])
    await read(ch)
    [statement] = ch.calls
    lists = [v for v in statement.params.values() if isinstance(v, list)]
    assert len(lists) > 2 and all(ch_params.fits(v) for v in lists)
    bound = [a for k, part in statement.params.items() if k.split("_")[0] == name for a in part]
    assert bound == _ADDRESSES
