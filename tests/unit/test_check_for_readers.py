"""Which readers every item's list admits, as a write drawn from per-item reads asks it
(`item_check.check_for_readers`): the evidence that does not depend on the reader is read
once and each reader is judged in Python, so the statements do not grow with the people;
an item no shared-credential source currently lists admits nobody, and a failed read
answers None. Which items left Loom (`item_check.gone`) is read from the same facts: an
item whose document, mirror or source left is gone, and one whose listing is stale, whose
source reads under another credential than a shared one or is observed, which a check
refuses, is not."""

from __future__ import annotations

import functools
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import reader_identity
from server.auth.reader_identity import ReaderIdentity
from server.core import pg
from server.core.label_scope import RETIRED_ITEM, ItemRef
from server.knowledge.app import item_check
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.group_cap import CAP_GROUP

ORG = "acme"
MIRROR = "acl-" + "ab" * 12
SID = "0b6c6c1e-6f2b-4d8a-9f43-2c1f5f8d7a10"


def _uri(n: int) -> str:
    return f"https://docs.example.com/{n}#{SID}"


ITEMS = (ItemRef(MIRROR, _uri(1)), ItemRef(MIRROR, _uri(2)))


class Store:
    """The evidence a check reads, and every statement it issued."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.credential = "shared"
        self.generation = ""  # a crawl source's listing's generation
        self.listed_at = datetime.now(UTC)
        self.access = {
            _uri(1): AccessList(domains=("example.com",)),
            _uri(2): AccessList(emails=("ada@example.com", "bo@example.com")),
        }
        self.fail = False
        self.mirror_live = True
        self.source_active = True
        # Whether the source is observed: its presenters list it, so no listing row names it.
        self.observed = False
        self.superseded: set[str] = set()


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()
    monkeypatch.setattr(pg, "enabled", lambda: False)

    def note(name: str) -> None:
        s.statements.append(name)
        if s.fail:
            raise RuntimeError("down")

    async def owners_of(keys: Any, *, live_only: bool = False) -> dict[tuple[str, str], str]:
        note("owners_of")
        return {(ORG, MIRROR): "drive"} if s.mirror_live else {}

    async def active_sources(
        org: str, namespaces: list[str], *, observed: bool = False, **_: Any
    ) -> list[dict[str, Any]]:
        note("active_sources")
        access = "observed" if s.observed else "mirrored"
        row = {
            "namespace": "drive",
            "name": "files",
            "source_id": SID,
            "credential_mode": s.credential,
        }
        return (
            [{**row, "access": access}] if s.source_active and (observed or not s.observed) else []
        )

    async def listings(org: str, pairs: Any) -> list[dict[str, Any]]:
        note("listings")
        if s.observed:
            return []
        return [
            {
                "namespace": m,
                "source_id": sid,
                "started_at": s.listed_at,
                "crawl_generation": s.generation,
            }
            for m, sid in pairs
        ]

    async def metadata(org: str, pairs: Any) -> list[dict[str, Any]]:
        note("metadata")
        return [
            {
                "org": ORG,
                "namespace": MIRROR,
                "source_uri": uri,
                "tags": [f"source-id:{SID}"],
                "access_json": to_json(s.access[uri]),
                "superseded_at": datetime.now(UTC) if uri in s.superseded else None,
            }
            for _, uri in pairs
        ]

    async def group_members(org: str, groups: Any, emails: Any, **_: Any) -> list[dict[str, Any]]:
        note("group_members")
        return []

    async def resolve_readers(org: str, subjects: Any, **_: Any) -> dict[str, Any]:
        note("resolve_readers")
        return {
            p: ReaderIdentity(p, frozenset({p}), frozenset({p.partition("@")[2]}))
            for p in subjects
            if "@" in p
        }

    monkeypatch.setattr(item_check.mirrors_repo, "owners_of", owners_of)
    monkeypatch.setattr(item_check.store, "active_sources", active_sources)
    monkeypatch.setattr(item_check.store, "listings", listings)
    monkeypatch.setattr(item_check.store, "metadata", metadata)
    monkeypatch.setattr(item_check.store, "group_members", group_members)
    monkeypatch.setattr(reader_identity, "resolve_readers", resolve_readers)
    return s


async def test_each_reader_is_judged_by_every_items_list(store: Store) -> None:
    people = ["ada@example.com", "bo@example.com", "cy@example.com", "dee@other.example"]
    got = await item_check.check_for_readers(ORG, ITEMS, people)
    assert got == {"ada@example.com", "bo@example.com"}


async def test_the_statements_do_not_grow_with_the_people(store: Store) -> None:
    await item_check.check_for_readers(ORG, ITEMS, ["ada@example.com"])
    one = list(store.statements)
    store.statements.clear()
    many = [f"p{i}@example.com" for i in range(2_000)]
    await item_check.check_for_readers(ORG, ITEMS, many)
    assert store.statements == one


async def test_stop_at_refusal_stops_at_the_first_refused_person(store: Store) -> None:
    people = ["ada@example.com", "cy@example.com", "bo@example.com"]
    got = await item_check.check_for_readers(ORG, ITEMS, people, stop_at_refusal=True)
    assert got == {"ada@example.com"}


async def test_an_item_no_shared_source_lists_now_admits_nobody(store: Store) -> None:
    store.credential = "connected"
    assert await item_check.check_for_readers(ORG, ITEMS, ["ada@example.com"]) == frozenset()
    store.credential = "shared"
    store.listed_at = datetime.now(UTC) - timedelta(days=30)
    assert await item_check.check_for_readers(ORG, ITEMS, ["ada@example.com"]) == frozenset()


async def test_a_failed_read_answers_none(store: Store) -> None:
    store.fail = True
    assert await item_check.check_for_readers(ORG, ITEMS, ["ada@example.com"]) is None


async def test_no_items_or_no_people_read_nothing(store: Store) -> None:
    assert await item_check.check_for_readers(ORG, (), ["ada@example.com"]) == {"ada@example.com"}
    assert await item_check.check_for_readers(ORG, ITEMS, []) == frozenset()
    assert store.statements == []


async def test_each_item_answers_the_people_its_own_list_admits(store: Store) -> None:
    """Fails when an item is judged by another item's list, or when the statements grow
    with the items: each item's people are judged by that item's list alone, in one read."""
    asked = {
        ITEMS[0]: ["ada@example.com", "dee@other.example"],
        ITEMS[1]: ["bo@example.com", "cy@example.com"],
    }
    got = await item_check.readers_by_item(ORG, asked)
    assert got == {ITEMS[0]: ({"ada@example.com"}, set()), ITEMS[1]: ({"bo@example.com"}, set())}
    assert store.statements.count("metadata") == 1


async def test_first_only_stops_at_the_first_admitted_person(store: Store) -> None:
    asked = {ITEMS[1]: ["cy@example.com", "ada@example.com", "bo@example.com"]}
    got = await item_check.readers_by_item(ORG, asked, first_only=True)
    assert got == {ITEMS[1]: ({"ada@example.com"}, set())}


async def test_an_item_that_cannot_be_judged_is_left_out_and_one_that_refuses_is_empty(
    store: Store,
) -> None:
    """Fails when an item the check cannot judge reads as a list that refuses everyone,
    which would name a decision unreviewed or an owner refused on a guess."""
    asked = {ITEMS[0]: ["dee@other.example"], ITEMS[1]: ["cy@example.com"]}
    nobody = item_check.ItemReaders(frozenset())
    assert await item_check.readers_by_item(ORG, asked) == dict.fromkeys(ITEMS, nobody)
    store.credential = "connected"
    assert await item_check.readers_by_item(ORG, asked) == {}
    store.credential = "shared"
    store.fail = True
    assert await item_check.readers_by_item(ORG, asked) is None
    assert await item_check.readers_by_item(ORG, {}) == {}


async def test_a_refused_person_whose_identity_is_unresolved_is_named_apart(store: Store) -> None:
    """Fails when a person whose identity could not be resolved (`handle` here, which the
    stub resolves to none) reads as refused, which would name a decision unreviewed or an
    owner refused because one identity read reached its bound, or when that person drops
    the item's verdict on everyone else asked; a `first_only` check stops at the first
    admitted person."""
    asked = {ITEMS[0]: ["ada@example.com", "handle"], ITEMS[1]: ["handle", "cy@example.com"]}
    assert await item_check.readers_by_item(ORG, asked) == {
        ITEMS[0]: ({"ada@example.com"}, {"handle"}),
        ITEMS[1]: (set(), {"handle"}),
    }
    got = await item_check.readers_by_item(ORG, asked, first_only=True)
    assert got == {ITEMS[0]: ({"ada@example.com"}, set()), ITEMS[1]: (set(), {"handle"})}


async def test_a_crawl_item_is_judged_by_its_listing_of_the_current_generation(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an item of a crawl-credential source whose approval a read honours is
    left unjudged, when one listed under another generation or whose approval fails is
    judged, or when a write's check for readers judges one."""
    from server.knowledge.app import crawl_authority
    from server.knowledge.store import sources as source_store

    approved = [True]

    async def latest_source(org: str, namespace: str, name: str) -> Any:
        assert (namespace, name) == ("drive", "files")
        return SimpleNamespace(source_id=SID, crawl_generation="g2")

    async def validate_indexed(source: Any) -> None:
        if not approved[0]:
            raise RuntimeError("the approval expired")

    monkeypatch.setattr(source_store, "latest_source", latest_source)
    monkeypatch.setattr(crawl_authority, "validate_indexed", validate_indexed)
    store.credential, store.generation = "crawl", "g2"
    asked = {ITEMS[1]: ["ada@example.com", "cy@example.com"]}
    assert await item_check.readers_by_item(ORG, asked) == {ITEMS[1]: ({"ada@example.com"}, set())}
    store.generation = "g1"
    assert await item_check.readers_by_item(ORG, asked) == {}
    store.generation, approved[0] = "g2", False
    assert await item_check.readers_by_item(ORG, asked) == {}
    approved[0] = True
    assert await item_check.check_for_readers(ORG, [ITEMS[1]], ["ada@example.com"]) == set()


async def test_a_write_check_reads_no_listing_once_an_item_cannot_be_judged(store: Store) -> None:
    """Fails when a check for readers, which needs every item judged, reads the listings
    after an item's source turned out to read under a credential it does not judge."""
    store.credential = "connected"
    assert await item_check.check_for_readers(ORG, ITEMS, ["ada@example.com"]) == set()
    assert "listings" not in store.statements


async def test_items_sharing_a_list_judge_each_person_once(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when each of many items with one list judges every person again, which grows
    the work with the items times the people."""
    judged: list[str] = []
    real = item_check._admits_all

    def counting(evidence: Any, reader: Any, held: Any, owners: Any) -> bool:
        judged.append(reader.subject if reader is not None else "")
        return real(evidence, reader, held, owners)

    monkeypatch.setattr(item_check, "_admits_all", counting)
    store.access[_uri(3)] = store.access[_uri(2)]
    shared = (ITEMS[1], ItemRef(MIRROR, _uri(3)))
    people = ["cy@example.com", "ada@example.com"]
    got = await item_check.readers_by_item(ORG, dict.fromkeys(shared, people))
    assert got == dict.fromkeys(shared, ({"ada@example.com"}, set()))
    assert sorted(judged) == ["ada@example.com", "cy@example.com"]


async def test_group_members_are_judged_under_each_items_own_source(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A group admits a reader only on a fresh, live membership row of the item's own
    source that names one of their emails, of a source whose over-cap row does not name
    them; the rows are read once for every reader, each naming which of the readers'
    emails it lists and no other member."""
    store.access = {
        _uri(1): AccessList(groups=("eng",)),
        _uri(2): AccessList(groups=("eng", "ops")),
    }
    now = datetime.now(UTC)

    def row(group: str, members: list[str], **more: Any) -> dict[str, Any]:
        base = {"namespace": MIRROR, "source_id": SID, "group": group, "deleted": 0}
        return {**base, "members": members, "read_at": now, **more}

    rows = [
        row("eng", [f"p{i}@example.com" for i in range(0, 2_000, 2)]),
        row("ops", [" P1@Example.com "]),
        # Another source's group of the same name, a deleted row and a stale one prove nothing.
        row("eng", ["p1@example.com"], source_id="another-source"),
        row("eng", ["p3@example.com"], deleted=1),
        row("eng", ["p5@example.com"], read_at=now - timedelta(days=30)),
        # The source's over-cap row: a reader in more of its groups than the cap is
        # admitted by none of them.
        row(CAP_GROUP, ["p2@example.com"]),
    ]
    asked: list[Any] = []

    async def named_group_members(
        org: str, groups: Any, emails: frozenset[str], **_: Any
    ) -> list[dict[str, Any]]:
        asked.append(groups)
        shown = []
        for r in rows:
            members = {m.strip().lower() for m in r["members"]}
            held = sorted(members & emails)
            base = {k: v for k, v in r.items() if k != "members"}
            shown.append({**base, "holds": bool(held), "named": held, "everyone": False})
        return shown

    monkeypatch.setattr(item_check.store, "named_group_members", named_group_members)
    people = [f"p{i}@example.com" for i in range(2_000)]
    got = await item_check.check_for_readers(ORG, ITEMS, people)
    assert got == {f"p{i}@example.com" for i in range(0, 2_000, 2)} - {"p2@example.com"}
    groups = [(MIRROR, SID, CAP_GROUP), (MIRROR, SID, "eng"), (MIRROR, SID, "ops")]
    assert asked == [groups]
    assert await item_check.check_for_readers(ORG, ITEMS[1:], ["p1@example.com"]) == {
        "p1@example.com"
    }


async def test_list_owners_resolve_in_the_readers_read(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An owner admits the reader its address is read as, and the owners of any number of
    lists cost no statement of their own: they resolve in the one read of the readers."""
    asked: list[list[str]] = []
    handles = {"ann@example.com": "ann", "Bo@Example.com": "bo", "cy@example.com": "cy"}

    async def resolve_readers(org: str, subjects: Any, **_: Any) -> dict[str, Any]:
        asked.append(list(subjects))
        store.statements.append("resolve_readers")
        return {s: ReaderIdentity(handles[s], frozenset({s}), frozenset()) for s in subjects}

    monkeypatch.setattr(reader_identity, "resolve_readers", resolve_readers)
    store.access = {_uri(1): AccessList(owner="Bo@Example.com"), _uri(2): AccessList()}
    got = await item_check.check_for_readers(ORG, ITEMS[:1], ["ann@example.com", "cy@example.com"])
    assert got == frozenset()
    assert asked == [["ann@example.com", "cy@example.com", "Bo@Example.com"]]
    one = list(store.statements)

    store.statements.clear()
    owners = [f"o{i}@example.com" for i in range(500)]
    handles.update({o: o.partition("@")[0] for o in owners})
    handles["o7@example.com"] = "cy"
    store.access = {_uri(n): AccessList(owner=o) for n, o in enumerate(owners)}
    items = [ItemRef(MIRROR, _uri(n)) for n in range(len(owners))]
    assert await item_check.check_for_readers(ORG, items[7:8], ["cy@example.com"]) == {
        "cy@example.com"
    }
    store.statements.clear()
    await item_check.check_for_readers(ORG, items, ["ann@example.com"])
    assert store.statements == one


async def test_a_failed_read_is_logged(store: Store, caplog: pytest.LogCaptureFixture) -> None:
    store.fail = True
    with caplog.at_level("WARNING", logger=item_check.log.name):
        assert await item_check.check_for_readers(ORG, ITEMS, ["ada@example.com"]) is None
    assert "reader check of org" in caplog.text


async def test_identities_a_caller_holds_are_not_resolved_again(store: Store) -> None:
    """A caller that checks several item sets against the same people passes the identities
    the first check resolved, and the next resolves only the subjects it lacks."""
    people = ["ada@example.com", "bo@example.com", "cy@example.com"]
    identities: dict[str, Any] = {}
    first = await item_check.check_for_readers(ORG, ITEMS, people, identities=identities)
    assert set(identities) == set(people) and store.statements.count("resolve_readers") == 1
    again = await item_check.check_for_readers(ORG, ITEMS[:1], people, identities=identities)
    assert (first, again) == ({"ada@example.com", "bo@example.com"}, set(people))
    assert store.statements.count("resolve_readers") == 1


async def test_items_that_share_a_list_are_judged_once_per_reader(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = AccessList(domains=("example.com",))
    store.access = {_uri(1): shared, _uri(2): shared}
    judged: list[str] = []

    def allows(access: AccessList, **reader: Any) -> bool:
        judged.append(reader["subject"])
        return True

    monkeypatch.setattr(item_check, "allows", allows)
    people = ["ada@example.com", "bo@example.com"]
    assert await item_check.check_for_readers(ORG, ITEMS, people) == set(people)
    assert judged == people


async def test_the_group_read_binds_the_readers_addresses_in_parts_that_fit() -> None:
    """Thousands of readers' addresses pass one form field: the group read binds them a
    part at a time, each within the field, and joins each row's addresses across the
    parts."""
    from server.core import ch_params
    from server.knowledge.store import source_access as store

    emails = frozenset(f"reader.{i:05d}@example.com" for i in range(5_000))
    members = {"reader.00007@example.com", "reader.04999@example.com"}
    sent: list[list[str]] = []

    class _Ch:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            part = params["emails"]
            sent.append(part)
            held = sorted(members & set(part))
            row = {"namespace": MIRROR, "source_id": SID, "group": "eng", "read_at": 0}
            return [{**row, "deleted": 0, "holds": bool(held), "named": held, "everyone": 0}]

    rows = await store.named_group_members(ORG, [(MIRROR, SID, "eng")], emails, ch=_Ch())
    assert len(sent) > 1 and sorted(e for part in sent for e in part) == sorted(emails)
    assert all(ch_params.fits(part) for part in sent)
    (row,) = rows
    assert row["holds"] and sorted(row["named"]) == sorted(members)


async def test_an_item_that_left_is_gone_and_one_a_check_refuses_for_now_is_not(
    store: Store,
) -> None:
    """Fails when `gone` lists an item some reader may still read, whose rows a delete of
    rows that read for nobody would then take: one whose listing is stale, which the next
    sync may freshen, and one of a source under another credential than a shared one, whose
    copies a read admits to their owner, though a check for readers refuses both; or when it
    misses one whose document, source or mirror left."""
    assert await item_check.gone(ORG, ITEMS) == frozenset()
    store.listed_at = datetime.now(UTC) - timedelta(days=30)
    assert await item_check.gone(ORG, ITEMS) == frozenset()
    assert await item_check.check_for_readers(ORG, ITEMS, ["ada@example.com"]) == frozenset()
    store.listed_at = datetime.now(UTC)
    store.credential = "connected"
    assert await item_check.gone(ORG, ITEMS) == frozenset()
    assert await item_check.check_for_readers(ORG, ITEMS, ["ada@example.com"]) == frozenset()
    store.credential = "shared"
    store.superseded = {_uri(2)}
    assert await item_check.gone(ORG, ITEMS) == {ITEMS[1]}
    assert await item_check.check_for_readers(ORG, ITEMS, ["ada@example.com"]) == frozenset()
    store.superseded = set()
    store.source_active = False
    assert await item_check.gone(ORG, ITEMS) == set(ITEMS)
    store.source_active = True
    store.mirror_live = False
    store.statements.clear()
    assert await item_check.gone(ORG, [*ITEMS, RETIRED_ITEM]) == {*ITEMS, RETIRED_ITEM}
    # No mirror is live: nothing past the mirrors is read.
    assert store.statements == ["owners_of"]
    store.statements.clear()
    assert await item_check.gone(ORG, [RETIRED_ITEM]) == {RETIRED_ITEM}
    assert store.statements == []


async def test_an_item_of_an_observed_source_is_not_gone_and_a_check_for_readers_admits_nobody(
    store: Store,
) -> None:
    """Fails when `gone` lists an item of an active observed source, which a read admits to
    its presenters (`source_access.prepare` binds observed sources), so the label upkeep
    would offer to delete rows its presenters still read; or when a check for readers
    admits anyone to such an item, which no source listing vouches for."""
    store.observed = True
    assert await item_check.gone(ORG, ITEMS) == frozenset()
    assert await item_check.check_for_readers(ORG, ITEMS, ["ada@example.com"]) == frozenset()
    store.superseded = {_uri(2)}
    assert await item_check.gone(ORG, ITEMS) == {ITEMS[1]}
    store.superseded = set()
    store.source_active = False
    assert await item_check.gone(ORG, ITEMS) == set(ITEMS)


async def test_the_group_reads_bind_the_groups_in_parts_that_fit() -> None:
    """Fails when the (mirror, source, group) triples a check or a binding's dry run reads
    are bound whole: past one form field's worth ClickHouse refuses the statement, and a
    source with thousands of groups answers an error."""
    from server.core import ch_params
    from server.knowledge.store import source_access as store

    groups = [(MIRROR, SID, f"team-{i:05d}") for i in range(3_000)]
    sent: list[list[tuple[str, str, str]]] = []

    class _Ch:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            part = params["groups"]
            sent.append(part)
            assert params["limit"] == len(part)
            row = {"read_at": 0, "deleted": 0, "holds": False, "named": [], "everyone": 0}
            return [{"namespace": m, "source_id": s, "group": g, **row} for m, s, g in part]

    emails = frozenset({"ada@example.com"})
    named = await store.named_group_members(ORG, groups[::-1], emails, ch=_Ch())
    parts = len(sent)
    listed = await store.group_member_lists(ORG, groups[::-1], most=50, ch=_Ch())
    assert parts > 1 and len(sent) == 2 * parts
    for read in (sent[:parts], sent[parts:]):
        assert [g for part in read for g in part] == groups
    assert all(ch_params.fits(part) for part in sent)
    assert len(named) == len(listed) == len(groups)


async def test_a_list_check_counts_each_persons_lists_and_group_rows_against_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a binding's dry run judges past its bound: each person costs every list
    and every group row read for the people, so a source whose lists name many groups
    judges nobody rather than hold a thread for the whole of it. Under the bound each
    person is judged by their own identity, and one not resolved only by a list open to
    anyone."""
    from server.knowledge.domain.sources import GroupEvidence

    async def resolve_readers(org: str, subjects: Any, **_: Any) -> dict[str, Any]:
        return {
            s: ReaderIdentity(s, frozenset({s}), frozenset()) if "@" in s else None
            for s in subjects
        }

    rows: list[dict[str, Any]] = [{"group": f"team-{i}"} for i in range(3)]

    async def group_rows(*_: Any) -> tuple[list[dict[str, Any]], list[Any]]:
        return rows, []

    monkeypatch.setattr(reader_identity, "resolve_readers", resolve_readers)
    monkeypatch.setattr(item_check, "_group_rows", group_rows)
    lists = [AccessList(emails=("ada@example.com",)), AccessList(anyone=True)]
    people = ["ada@example.com", "bo@example.com", "zed"]
    key, evidence = (MIRROR, SID), GroupEvidence()
    # Three people, each judged against two lists and three group rows: fifteen steps,
    # where the lists alone would be six.
    judge = functools.partial(
        item_check.lists_admitting, ORG, key, lists, people, evidence=evidence, bound_s=60
    )
    assert await judge(most=14) is None
    rows.clear()
    assert await judge(most=5) is None
    judged = await judge(most=6)
    assert judged == [frozenset({"ada@example.com"}), frozenset(people)]
