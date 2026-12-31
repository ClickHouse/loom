"""Access groups on a content shard (docs/architecture/content-shards.md#access-groups):
interning, members and principals, the bitmap entries, the shard's statements on
clickhouse-local, the narrowing as a superset of main's check, and the withholding terms
against main's `Withheld.hides_address` and `kept`."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from server.auth.aliases import tie_key
from server.auth.reader_identity import BotReader, ReaderIdentity
from server.core import ch, ch_params, grant_cache
from server.knowledge.app import access_scope, copy_freshness, source_access
from server.knowledge.app.copy_freshness import StampsUnread, Withheld
from server.knowledge.app.source_access import Mapped, ReadPlan
from server.knowledge.domain import access_groups as groups
from server.knowledge.domain.access_groups import (
    GROUP_ZERO,
    NIL_SOURCE,
    PRINCIPAL_ALL,
    PRINCIPAL_NAMESPACE,
    AccessScope,
    BitmapEntry,
    HeadTerms,
    IndexesExhausted,
    MirroredCopy,
    StoredList,
)
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.assigned_source import assigned_prefix
from server.knowledge.domain.group_cap import CAP_GROUP
from server.knowledge.domain.org_identity import DIRECT_SOURCE_ID, ORG_NAMESPACE, ORG_SOURCE_ID
from server.knowledge.domain.sources import EVIDENCE_ORG, GroupEvidence
from server.knowledge.store import access_groups as store
from server.knowledge.store import documents, group_members, org_identity
from server.knowledge.store import source_access as mirror_store
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit._group_read import answered

ORG_ID, NS_ID, MIRROR_ID = 3, 7, 8
SID = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"
SRC, OTHER_SRC = UUID(SID), UUID(OTHER)
MIRROR = "acl-" + "2" * 24
KEY = (MIRROR, SID)
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ANA = ReaderIdentity("ana", frozenset({"ana@example.com"}), frozenset({"example.com"}))
ZOE = ReaderIdentity("zoe", frozenset({"zoë@exämple.com"}), frozenset({"exämple.com"}))
BOB = ReaderIdentity("bob", frozenset({"bob@other.org"}), frozenset({"other.org"}))
HELPER = BotReader("sa:helper", ("helper",))
needs_ch = pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse")


def _list(**entries: Any) -> AccessList:
    return AccessList(**entries)


# -- interning -------------------------------------------------------------------------


def test_one_list_makes_one_id_and_one_set_of_members_in_every_bucket() -> None:
    access = _list(emails=("ana@example.com",), groups=("eng",))
    first = groups.list_group(NS_ID, SRC, access)
    again = groups.list_group(NS_ID, SRC, _list(groups=("eng",), emails=("ana@example.com",)))
    assert first == again and len(first.id) == 16
    # The first 16 bytes of SHA-256 over (ns_id, source, stored form), pinned so that every
    # process and build makes this id.
    form = f"{NS_ID}\x1f{SID}\x1f{to_json(access)}".encode()
    assert first.id == hashlib.sha256(form).digest()[:16]
    assert first.id.hex() == "ce65912ed73c6fba7a96eeebd2764ace"
    assert groups.list_group(NS_ID + 1, SRC, access).id != first.id
    assert groups.list_group(NS_ID, OTHER_SRC, access).id != first.id
    # Two buckets interning the list at once: one id and one set of member rows, which
    # ReplacingMergeTree keeps once, and each bucket's own row with an index of its range.
    in_3 = groups.intern([first], bucket=3, stored={}, largest=None)
    in_4 = groups.intern([again], bucket=4, stored={}, largest=None)
    names = {"org": "acme", "namespace": MIRROR}
    assert store.member_rows(ORG_ID, MIRROR_ID, in_3, **names) == store.member_rows(
        ORG_ID, MIRROR_ID, in_4, **names
    )
    rows = [
        *store.group_rows(ORG_ID, MIRROR_ID, 3, in_3, **names),
        *store.group_rows(ORG_ID, MIRROR_ID, 4, in_4, **names),
    ]
    assert [(r["access_group"], r["bucket"], r["group_index"]) for r in rows] == [
        (first.id, 3, 3 << 26),
        (first.id, 4, 4 << 26),
    ]


def test_a_list_read_again_names_its_group_and_keeps_its_index() -> None:
    # A worker's copy is uploaded again with its list read anew: one group and one index,
    # however often, and the stored list carries no time.
    reads = [
        _list(emails=("ana@example.com",), checked_at=(NOW + timedelta(hours=h)).isoformat())
        for h in range(3)
    ]
    found = [groups.list_group(MIRROR_ID, SRC, access) for access in reads]
    assert len({g.id for g in found}) == 1 and found[0] == found[2]
    assert found[0].access_json == to_json(_list(emails=("ana@example.com",)))
    first = groups.intern(found[:1], bucket=0, stored={}, largest=None)
    again = groups.intern(found[1:], bucket=0, stored=dict(first.indexes), largest=first.largest)
    assert again.indexes == first.indexes and again.largest == first.largest
    # Admission puts each copy's own time back on the group's list.
    copy = groups.copy_list(found[0].access_json, reads[1].checked_at)
    assert copy == to_json(reads[1])
    assert groups.copy_list(found[0].access_json, "") == found[0].access_json
    assert groups.copy_list(found[0].access_json, "2026-01-01T00:00:00") == ""  # no offset
    assert groups.copy_list("", NOW.isoformat()) == ""  # an unread list stays unread


def test_an_index_depends_on_the_bucket_number_and_sequence_alone() -> None:
    # 64 consecutive buckets, the most a shard holds of a namespace, never share a range.
    spans = [groups.index_range(b) for b in range(130, 194)]
    assert len({i for s in spans for i in (s.start, s.stop - 1)}) == 128
    assert all(a.stop <= b.start or b.stop <= a.start for a in spans for b in spans if a != b)
    assert all(len(s) == 1 << 26 for s in spans)
    # A split that moves bucket 69 elsewhere keeps its indexes: the shard plays no part.
    group = groups.list_group(NS_ID, SRC, _list(emails=("ana@example.com",)))
    moved = groups.intern([group], bucket=69, stored={}, largest=None)
    assert moved.indexes == {group.id: 5 << 26} and groups.index_range(69) == groups.index_range(5)


def _three() -> list[groups.Group]:
    return [
        groups.list_group(NS_ID, SRC, _list(emails=(f"{name}@example.com",)))
        for name in ("ana", "bob", "cy")
    ]


def test_interning_keeps_a_stored_index_and_continues_above_the_largest() -> None:
    one, two, three = _three()
    base = groups.index_range(2).start
    first = groups.intern([one, two, one], bucket=2, stored={}, largest=None)
    assert first.groups == (one, two)
    assert first.indexes == {one.id: base, two.id: base + 1} and first.largest == base + 1
    second = groups.intern([two, three], bucket=2, stored={two.id: base + 1}, largest=base + 1)
    assert second.indexes == {two.id: base + 1, three.id: base + 2} and second.largest == base + 2
    # Its rows cover every group the batch references, the stored one too.
    names = {"org": "acme", "namespace": MIRROR}
    assert [r["access_group"] for r in store.group_rows(ORG_ID, 8, 2, second, **names)] == [
        two.id,
        three.id,
    ]
    assert {r["access_group"] for r in store.member_rows(ORG_ID, 8, second, **names)} == {
        two.id,
        three.id,
    }
    # A batch of stored groups alone issues nothing.
    assert groups.intern([one], bucket=2, stored={one.id: base}, largest=base + 2).largest == (
        base + 2
    )


def test_a_batch_past_the_buckets_indexes_is_refused_whole() -> None:
    one, two, three = _three()
    span = groups.index_range(1)
    with pytest.raises(IndexesExhausted):
        groups.intern([one, two], bucket=1, stored={}, largest=span.stop - 2)
    assert groups.intern([one], bucket=1, stored={}, largest=span.stop - 2).indexes == {
        one.id: span.stop - 1
    }
    # A stored group takes no index.
    fits = groups.intern([one, two], bucket=1, stored={one.id: span.start}, largest=span.stop - 2)
    assert fits.indexes == {one.id: span.start, two.id: span.stop - 1}
    with pytest.raises(IndexesExhausted):
        groups.intern([three], bucket=1, stored={}, largest=span.stop - 1)
    with pytest.raises(ValueError, match="not of bucket"):
        groups.intern([one], bucket=1, stored={}, largest=groups.index_range(2).start)


def test_bitmap_entries_of_each_kind_of_group() -> None:
    access = _list(emails=("ana@example.com",), domains=("example.com",))
    org_wide = groups.list_group(NS_ID, SRC, access)
    ana = groups.principal_id("e:ana@example.com")
    domain = groups.principal_id("d:example.com")
    # Its domain is fetch only: under the group's source, which search counts only while
    # the source shows org-wide copies.
    assert sorted(groups.bitmap_entries(org_wide, 9)) == sorted(
        [
            BitmapEntry(ana, NIL_SOURCE, 9),
            BitmapEntry(domain, SRC, 9),
            BitmapEntry(PRINCIPAL_ALL, SRC, 9),
        ]
    )
    wide = groups.namespace_group(NS_ID, SRC)
    assert wide.namespace_wide and not wide.members and wide.id != GROUP_ZERO
    assert groups.bitmap_entries(wide, 4) == [
        BitmapEntry(PRINCIPAL_NAMESPACE, SRC, 4),
        BitmapEntry(PRINCIPAL_ALL, SRC, 4),
    ]
    zero = groups.namespace_group(NS_ID, NIL_SOURCE)
    assert zero.id == GROUP_ZERO and not zero.members
    assert groups.bitmap_entries(zero, 0) == [
        BitmapEntry(PRINCIPAL_NAMESPACE, NIL_SOURCE, 0),
        BitmapEntry(PRINCIPAL_ALL, NIL_SOURCE, 0),
    ]
    interned = groups.intern([org_wide, wide], bucket=0, stored={}, largest=None)
    assert interned.entries() == [
        *groups.bitmap_entries(org_wide, 0),
        *groups.bitmap_entries(wide, 1),
    ]


def test_a_bitmap_row_counts_the_code_rows_its_batch_inserts_under_its_indexes() -> None:
    ana = groups.principal_id("e:ana@example.com")
    team = groups.list_group(NS_ID, SRC, _list(emails=("ana@example.com",)))
    solo = groups.list_group(NS_ID, SRC, _list(emails=("ana@example.com", "bob@other.org")))
    wide = groups.namespace_group(NS_ID, SRC)
    interned = groups.intern([team, solo, wide], bucket=0, stored={}, largest=None)
    t, s, w = (interned.indexes[g.id] for g in (team, solo, wide))
    # Three code rows under `team`, none under `solo`, which the batch inserts again only to
    # keep it, and two under the namespace-wide group.
    rows = {
        (r.principal, r.source): r for r in groups.bitmap_rows(interned.entries(), {t: 3, w: 2})
    }
    assert rows[(ana, NIL_SOURCE)] == groups.BitmapRow(ana, NIL_SOURCE, (t, s), 3)
    bob = groups.principal_id("e:bob@other.org")
    assert rows[(bob, NIL_SOURCE)] == groups.BitmapRow(bob, NIL_SOURCE, (s,), 0)
    assert rows[(PRINCIPAL_NAMESPACE, SRC)] == groups.BitmapRow(PRINCIPAL_NAMESPACE, SRC, (w,), 2)
    assert rows[(PRINCIPAL_ALL, SRC)] == groups.BitmapRow(PRINCIPAL_ALL, SRC, (t, s, w), 5)
    assert len(rows) == 4
    # Nothing coded: every row is still written, counting none.
    assert {r.row_count for r in groups.bitmap_rows(interned.entries(), {})} == {0}


# -- members and principals ------------------------------------------------------------


def _keys(*keys: str) -> set[bytes]:
    return {groups.principal_id(k) for k in keys}


def test_members_key_an_upstream_group_by_the_source_whose_memberships_prove_it() -> None:
    names_eng = _list(groups=("eng",))
    in_a = groups.principals(subject="ana", emails=["ana@example.com"], groups=[(SID, "eng")])
    of_b = {m.principal for m in groups.members(names_eng, OTHER_SRC)}
    of_a = {m.principal for m in groups.members(names_eng, SRC)}
    assert not in_a & of_b and in_a & of_a
    # Each entry is keyed under the source and under the org identity source, whichever
    # evidence the source declares when the list is read.
    assert of_a == _keys(f"g:{SID}:eng", f"g:{ORG_SOURCE_ID}:eng")
    # Group names are compared as the stored keys spell them.
    assert groups.group_key(SID, " Eng\t") == f"g:{SID}:eng"


def test_a_non_ascii_entry_is_keyed_by_its_spelling_alone() -> None:
    # Both sides are spelled in Python, as main's check compares them: no key every reader
    # with a non-ASCII address holds.
    access = _list(emails=("Zoë@Exämple.com",), domains=("exämple.com",), owner="Zoë@exämple.com")
    found = {m.principal for m in groups.members(access, SRC)}
    assert found == _keys("e:zoë@exämple.com", "d:exämple.com", "owner:zoë@exämple.com")
    assert found <= groups.principals(
        subject="zoe", emails=["zoë@exämple.com"], domains=["exämple.com"]
    )
    other = groups.principals(subject="zoe", emails=["zoe@xn--exmple-cua.com"], domains=["x.com"])
    assert not found & other


@pytest.mark.parametrize(
    ("access", "classified", "fetch_only"),
    [
        (_list(domains=("example.com",)), False, {"d:example.com"}),
        (_list(anyone=True, discoverability="link"), False, {"anyone"}),
        (_list(anyone=True), True, {"anyone"}),  # a worker's anyone is a link
        (_list(anyone=True), False, set()),  # public: anyone finds it
        (_list(domains=("example.com",), discoverability="group"), False, set()),
        (
            _list(emails=("ana@example.com",), domains=("exämple.com",), owner="o"),
            False,
            {"d:exämple.com"},
        ),
    ],
)
def test_an_org_wide_or_link_list_row_no_entry_names_is_fetch_only(
    access: AccessList, classified: bool, fetch_only: set[str]
) -> None:
    # Whatever the source's `discover_org_wide`, which the read applies (`access_sql`'s
    # `shown`). `classified` still changes the rows of a list stored with no class, but a
    # source's credential mode is fixed when it is created and its id is part of the group
    # id, so each group has one set of rows.
    found = groups.members(access, SRC, classified=classified)
    assert {m.principal for m in found if m.fetch_only} == _keys(*fetch_only)
    # The owner, emails and groups name a reader: never fetch only.
    named = _keys(*(groups.owner_key(o) for o in [access.owner] if o))
    named |= _keys(*(f"e:{e}" for e in access.emails))
    assert not {m.principal for m in found if m.fetch_only} & named


def test_an_unread_list_has_no_members_and_its_group_admits_nobody() -> None:
    unread = groups.list_group(MIRROR_ID, SRC, AccessList(unread=True))
    assert unread.members == () and unread.access_json == ""
    assert groups.bitmap_entries(unread, 1) == [BitmapEntry(PRINCIPAL_ALL, SRC, 1)]


def test_a_caller_with_no_person_holds_anyone_alone() -> None:
    assert groups.principals() == _keys("anyone")
    assert groups.principals(subject="Ana") == _keys("anyone", "owner:ana")


def test_a_list_owner_is_matched_only_by_the_spellings_of_its_person() -> None:
    def owner(access: AccessList) -> set[bytes]:
        return {m.principal for m in groups.members(access, SRC)}

    ana = groups.principals(subject="ana", emails=["Ana@Example.com"])
    bob = groups.principals(subject="bob", emails=["bob@other.org"])
    # By the login handle, and by a verified address main's directory maps to it.
    for spelling in ("ana", " ANA ", "ana@example.com", "ANA@example.com"):
        assert owner(_list(owner=spelling)) <= ana and not owner(_list(owner=spelling)) & bob
    # A non-ASCII address by its own spelling, as main's directory ties it by ASCII case.
    zoe = groups.principals(subject="zoe", emails=["zoë@exämple.com"])
    assert owner(_list(owner="Zoë@exämple.com")) <= zoe
    assert not owner(_list(owner="Zoë@exämple.com")) & (ana | bob)
    # A bot holds no owner key.
    helper = groups.principals(emails=["ana@example.com"])
    assert not owner(_list(owner="ana@example.com")) & helper


# -- the narrowing against main's check ------------------------------------------------

MEMBERSHIPS = [
    # ana in eng read now, in ops read past the bound; bob in a group of another source
    # with the same name; ana in a directory group whose address a list may name.
    {"namespace": MIRROR, "source_id": SID, "group": "eng", "read_at": NOW},
    {"namespace": MIRROR, "source_id": SID, "group": "ops", "read_at": NOW - timedelta(hours=2)},
    {"namespace": MIRROR, "source_id": OTHER, "group": "eng", "read_at": NOW, "who": "bob"},
    {"namespace": ORG_NAMESPACE, "source_id": ORG_SOURCE_ID, "group": "dir-eng", "read_at": NOW},
]
WHO = {"ana": ["ana@example.com", "zoë@exämple.com"], "bob": ["bob@other.org"]}


def _membership_rows() -> list[dict[str, Any]]:
    return [
        {
            **{k: v for k, v in row.items() if k != "who"},
            "members": WHO[str(row.get("who", "ana"))],
            "deleted": False,
        }
        for row in MEMBERSHIPS
    ]


class Evidence:
    """Main's membership store and the directory, and the reads made of them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows = _membership_rows()
        self.reads: list[str] = []
        monkeypatch.setattr(mirror_store, "group_members", self.group_members)
        monkeypatch.setattr(group_members, "groups_naming", self.groups_naming)
        monkeypatch.setattr(org_identity, "groups_of", self.groups_of)
        monkeypatch.setattr(org_identity, "groups_by_email", self.groups_by_email)

    async def group_members(
        self, _org: str, asked: Any, emails: frozenset[str]
    ) -> list[dict[str, Any]]:
        self.reads.append("group_members")
        wanted = set(map(tuple, asked))
        return answered(
            [r for r in self.rows if (r["namespace"], r["source_id"], r["group"]) in wanted],
            emails,
        )

    async def groups_naming(self, _org: str, emails: Iterable[str]) -> list[tuple[str, str]]:
        self.reads.append("groups_naming")
        mine = {e.lower() for e in emails}
        found = {
            (r["source_id"], r["group"])
            for r in self.rows
            if not r["deleted"] and mine & {m.strip().lower() for m in r["members"]}
        }
        return sorted(found)

    async def groups_of(self, _org: str, ids: Iterable[str]) -> list[dict[str, Any]]:
        return [{"group_id": g, "emails": ["eng-list@example.com"]} for g in ids if g == "dir-eng"]

    async def groups_by_email(self, _org: str, emails: Iterable[str]) -> dict[str, set[str]]:
        return {e: {"dir-eng"} for e in emails if e == "eng-list@example.com"}


@pytest.fixture
def evidence(monkeypatch: pytest.MonkeyPatch) -> Iterator[Evidence]:
    async def no_refresh(_plan: ReadPlan) -> None:
        return None

    access_scope.reset()
    monkeypatch.setattr(ReadPlan, "_refresh_scope", no_refresh)
    monkeypatch.setattr(source_access, "now", lambda: NOW)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    # main's directory: an address names the person whose verified address it is, matched
    # by ASCII case alone (`aliases.tie_key`); any other spelling stays as given
    people = {tie_key(e): r.subject for r in (ANA, ZOE, BOB) for e in r.emails}
    monkeypatch.setattr(
        source_access,
        "canonical_subject",
        AsyncMock(side_effect=lambda _o, s: people.get(tie_key(s), s)),
    )
    yield Evidence(monkeypatch)
    access_scope.reset()


# Each variant's plan fields, and whether its source's writer classes its lists.
VARIANTS: dict[str, tuple[dict[str, Any], bool]] = {
    "source": ({}, False),
    "opted in": ({"opted_in": frozenset({KEY})}, False),
    "worker-assigned": (
        {
            "document_bounds": {KEY: 3600},
            "identity_streams": frozenset({KEY}),
            "classified": frozenset({KEY}),
        },
        True,
    ),
    # The source's lists are interned as any other's: a source that switches its group
    # evidence after interning is each row of this variant.
    "org evidence": (
        {"org_evidence": {KEY: GroupEvidence(EVIDENCE_ORG, authoritative_directory=True)}},
        False,
    ),
}
READERS: dict[str, dict[str, Any]] = {
    "ana": {"reader": ANA},
    "zoe": {"reader": ZOE},
    "bob": {"reader": BOB},
    "bot in its mapping": {
        "bot": HELPER,
        "mappings": {KEY: Mapped(frozenset({"helper@example.com"}), frozenset({"eng"}))},
    },
    "bot outside its mapping": {
        "bot": HELPER,
        "mappings": {(MIRROR, OTHER): Mapped(frozenset({"helper@example.com"}))},
    },
    "nobody": {},
}
LISTS = {
    "named": _list(emails=("ana@example.com",)),
    "owner": _list(owner="ana"),
    "owner by address": _list(owner="Ana@Example.com"),
    "non-ascii owner": _list(owner="Zoë@exämple.com"),
    "bob's own": _list(owner="bob"),
    "fresh group": _list(groups=("eng",)),
    "org group": _list(groups=("dir-eng",)),
    "stale group": _list(groups=("ops",)),
    "org-wide, named by a stale group": _list(domains=("example.com",), groups=("ops",)),
    "org-wide": _list(domains=("example.com",)),
    "link": _list(anyone=True, discoverability="link"),
    "anyone": _list(anyone=True),
    "non-ascii": _list(emails=("zoë@exämple.com",)),
    "non-ascii domain": _list(domains=("exämple.com",)),
    "directory address": _list(groups=("eng-list@example.com",)),
    "bot email": _list(emails=("helper@example.com",)),
    "unread": AccessList(unread=True),
}


def _plan(variant: str, reader: str) -> tuple[ReadPlan, bool]:
    fields, classified = VARIANTS[variant]
    plan = ReadPlan("acme", sources={KEY: "docs"}, listing_starts={KEY: NOW})
    for name, value in {**fields, **READERS[reader]}.items():
        setattr(plan, name, value)
    return plan, classified


def _read(variant: str, name: str) -> AccessList:
    """The list `name` as the variant's source stores a copy's: a worker's read now."""
    access = LISTS[name]
    if variant == "worker-assigned" and not access.unread:
        return replace(access, checked_at=NOW.isoformat())
    return access


async def _judged(variant: str, reader: str, name: str) -> dict[str, bool]:
    plan, classified = _plan(variant, reader)
    access = _read(variant, name)
    group = groups.list_group(MIRROR_ID, SRC, access, classified=classified)
    held = await access_scope.plan_principals(plan)
    shown = access_scope.shown_sources(plan, MIRROR)
    fetched = {m.principal for m in group.members} & held
    searched = {m.principal for m in group.members if not m.fetch_only or SRC in shown} & held
    stored = {group.id: StoredList(SRC, group.access_json, namespace_wide=False)}
    copy = {b"copy": MirroredCopy(group.id, access.checked_at)}
    one = [(MIRROR, SID, to_json(access))]
    out = {
        "allows": bool(await plan.admits(one, shown=False)),
        "shown": bool(await plan.admits(one, shown=True)),
        "fetch": bool(fetched)
        and bool(await access_scope.mirror_admitted(plan, MIRROR, copy, stored, shown=False)),
        "search": bool(searched)
        and bool(await access_scope.mirror_admitted(plan, MIRROR, copy, stored, shown=True)),
        "join fetch": bool(fetched),
        "join search": bool(searched),
    }
    assert not plan.failed
    return out


async def test_the_principal_join_is_a_superset_of_mains_check(evidence: Evidence) -> None:
    """Over every list, reader and source kind: each list `allows` admits passes the join,
    a fetch serves exactly what `allows` admits, and search and listing exactly what
    `allows` and `discoverable` both admit."""
    admitted = shown = 0
    for variant in VARIANTS:
        for reader in READERS:
            for name in LISTS:
                case = (variant, reader, name)
                found = await _judged(*case)
                assert found["join fetch"] or not found["allows"], case
                assert found["join search"] or not found["shown"], case
                assert found["fetch"] == found["allows"], case
                assert found["search"] == found["shown"], case
                admitted += found["allows"]
                shown += found["shown"]
    assert admitted > shown > 20


@pytest.mark.parametrize(
    ("variant", "reader", "name", "fetch", "search"),
    [
        # The org-wide copy whose list names the reader only through a stale group: a
        # fetch serves it, search and listing do not.
        ("source", "ana", "org-wide, named by a stale group", True, False),
        ("opted in", "ana", "org-wide, named by a stale group", True, True),
        ("source", "ana", "stale group", False, False),
        ("source", "ana", "owner", True, True),
        ("source", "ana", "owner by address", True, True),
        ("source", "zoe", "non-ascii owner", True, True),
        ("source", "ana", "non-ascii owner", False, False),
        ("source", "ana", "bob's own", False, False),
        ("source", "bob", "owner", False, False),
        # A source whose group evidence switched after its lists were interned.
        ("org evidence", "ana", "org group", True, True),
        ("org evidence", "ana", "fresh group", False, False),
        ("source", "ana", "org group", False, False),
        ("source", "zoe", "non-ascii", True, True),
        ("source", "bob", "fresh group", False, False),  # his eng is another source's
        ("org evidence", "ana", "directory address", True, True),
        ("source", "ana", "directory address", False, False),
        ("source", "bot in its mapping", "fresh group", True, True),
        ("source", "bot in its mapping", "bot email", True, True),
        ("source", "bot outside its mapping", "bot email", False, False),
        ("source", "bot outside its mapping", "anyone", True, True),
        ("worker-assigned", "bob", "link", True, False),
        ("worker-assigned", "bob", "anyone", True, False),  # a worker's anyone is a link
        ("source", "nobody", "anyone", True, True),
        ("source", "nobody", "link", True, False),
        ("source", "ana", "unread", False, False),
    ],
)
async def test_each_rule_of_mains_check_holds_through_the_process(
    evidence: Evidence, variant: str, reader: str, name: str, fetch: bool, search: bool
) -> None:
    found = await _judged(variant, reader, name)
    assert (found["fetch"], found["search"]) == (fetch, search)


async def test_group_evidence_is_read_on_every_check_and_no_admission_is_kept(
    evidence: Evidence,
) -> None:
    plan, _ = _plan("source", "ana")
    group = groups.list_group(MIRROR_ID, SRC, LISTS["fresh group"])
    stored = {group.id: StoredList(SRC, group.access_json, False)}
    copies = {b"copy": MirroredCopy(group.id)}
    assert await access_scope.mirror_admitted(plan, MIRROR, copies, stored, shown=True) == {b"copy"}
    evidence.rows = [r for r in evidence.rows if r["group"] != "eng"]  # ana leaves eng
    assert not await access_scope.mirror_admitted(plan, MIRROR, copies, stored, shown=True)
    assert evidence.reads.count("group_members") == 2


async def test_a_workers_copies_share_a_group_and_are_each_judged_by_their_own_read(
    evidence: Evidence, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, classified = _plan("worker-assigned", "ana")
    fresh, old = (
        replace(LISTS["named"], checked_at=(NOW - timedelta(seconds=age)).isoformat())
        for age in (60, 7200)
    )
    group = groups.list_group(MIRROR_ID, SRC, fresh, classified=classified)
    assert groups.list_group(MIRROR_ID, SRC, old, classified=classified) == group
    stored = {group.id: StoredList(SRC, group.access_json, False)}
    copies = {
        b"fresh": MirroredCopy(group.id, fresh.checked_at),
        b"read with it": MirroredCopy(group.id, fresh.checked_at),
        b"old": MirroredCopy(group.id, old.checked_at),  # read past the source's bound
        b"no time": MirroredCopy(group.id),
        b"bad time": MirroredCopy(group.id, "yesterday"),
    }
    built: list[str] = []
    real = groups.copy_list

    def counted(form: str, checked_at: str) -> str:
        built.append(checked_at)
        return real(form, checked_at)

    monkeypatch.setattr(groups, "copy_list", counted)
    for shown in (False, True):
        assert await access_scope.mirror_admitted(plan, MIRROR, copies, stored, shown=shown) == {
            b"fresh",
            b"read with it",
        }
    # One list for each distinct (group, time), not one for each copy.
    assert len(built) == 2 * 4


async def test_a_switch_of_group_evidence_after_interning_keeps_the_admitted_reader_joined(
    evidence: Evidence,
) -> None:
    """A namespace admin may switch a source's `group_evidence` after its lists are
    interned (`knowledge.sources.update`): the members hold each entry under both sources
    of evidence, so whichever main reads, the reader it admits passes the join."""
    for name, by_source in (("fresh group", True), ("org group", False)):
        for variant, admitted in (("source", by_source), ("org evidence", not by_source)):
            found = await _judged(variant, "ana", name)
            assert (found["allows"], found["join fetch"]) == (admitted, True), (name, variant)


async def test_a_group_the_shard_does_not_hold_or_a_namespace_wide_one_admits_nobody(
    evidence: Evidence,
) -> None:
    plan, _ = _plan("source", "ana")
    wide = groups.namespace_group(MIRROR_ID, SRC)
    lists = {wide.id: StoredList(SRC, "", namespace_wide=True)}
    copies = {b"wide": MirroredCopy(wide.id), b"missing": MirroredCopy(b"\x01" * 16)}
    assert not await access_scope.mirror_admitted(plan, MIRROR, copies, lists, shown=False)
    assert not await access_scope.mirror_admitted(plan, MIRROR, copies, {}, shown=False)
    assert evidence.reads == []


async def test_lists_are_kept_by_group_id(monkeypatch: pytest.MonkeyPatch) -> None:
    access_scope.reset()
    one, two, _ = _three()
    held = {g.id: StoredList(SRC, g.access_json, False) for g in (one, two)}
    asked: list[list[bytes]] = []

    async def lists(_client: Any, _org_id: int, _ns_id: int, wanted: Any) -> Any:
        asked.append(list(wanted))
        return {g: held[g] for g in wanted if g in held}

    monkeypatch.setattr(store, "lists", lists)
    missing, client = b"\x01" * 16, cast(Any, None)
    assert await access_scope.group_lists(client, ORG_ID, MIRROR_ID, [one.id, missing]) == {
        one.id: held[one.id]
    }
    assert await access_scope.group_lists(client, ORG_ID, MIRROR_ID, [one.id, two.id]) == held
    # A group the shard did not hold is asked again: it may be interned since.
    assert asked == [[one.id, missing], [two.id]]
    await access_scope.group_lists(client, ORG_ID, MIRROR_ID + 1, [one.id])
    assert asked[-1] == [one.id]  # kept per namespace
    access_scope.reset()


async def test_a_request_carries_every_upstream_group_of_its_reader_uncapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    access_scope.reset()
    many = [(SID, f"team-{n}") for n in range(2_500)]
    monkeypatch.setattr(group_members, "groups_naming", AsyncMock(return_value=many))
    monkeypatch.setattr(org_identity, "groups_of", AsyncMock(return_value=[]))
    found = await access_scope.reader_principals("acme", ANA)
    assert len(found) == 2_500 + len(
        groups.principals(subject=ANA.subject, emails=ANA.emails, domains=ANA.domains)
    )
    last = groups.members(_list(groups=("team-2499",)), SRC)
    assert {m.principal for m in last} & found
    access_scope.reset()


async def test_principals_are_kept_per_reader_while_the_grant_fence_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    access_scope.reset()
    naming = AsyncMock(return_value=[(SID, "eng")])
    marks = {grant_cache.GRANTS: 1, grant_cache.GROUPS: 1}
    fence = {"fresh": True}
    monkeypatch.setattr(group_members, "groups_naming", naming)
    monkeypatch.setattr(grant_cache, "fresh", lambda: fence["fresh"])
    monkeypatch.setattr(grant_cache, "mark", lambda _org, kind: marks[kind])
    first = await access_scope.reader_principals("acme", ANA)
    assert await access_scope.reader_principals("acme", ANA) == first
    assert naming.await_count == 1
    marks[grant_cache.GROUPS] = 2  # Loom's own groups changed
    await access_scope.reader_principals("acme", ANA)
    assert naming.await_count == 2
    fence["fresh"] = False
    await access_scope.reader_principals("acme", ANA)
    assert naming.await_count == 3
    fence["fresh"] = True
    moved = replace(ANA, emails=frozenset({"ana@new.example"}))
    await access_scope.reader_principals("acme", ANA)  # kept by the read past the fence
    assert naming.await_count == 3
    await access_scope.reader_principals("acme", moved)  # another identity: read again
    assert naming.await_count == 4
    assert await access_scope.reader_principals("acme", None) == _keys("anyone")
    access_scope.reset()


async def test_kept_principals_are_bounded_by_their_size(monkeypatch: pytest.MonkeyPatch) -> None:
    # A reader's groups choose the size of a set: the cache drops readers by bytes too.
    access_scope.reset()
    naming = AsyncMock(return_value=[(SID, f"team-{n}") for n in range(1_000)])
    monkeypatch.setattr(group_members, "groups_naming", naming)
    monkeypatch.setattr(org_identity, "groups_of", AsyncMock(return_value=[]))
    monkeypatch.setattr(grant_cache, "fresh", lambda: True)
    monkeypatch.setattr(grant_cache, "mark", lambda _org, _kind: 1)
    bound = 1_500 * access_scope._PRINCIPAL_BYTES
    monkeypatch.setattr(access_scope._principals, "maxweight", bound)
    await access_scope.reader_principals("acme", ANA)
    await access_scope.reader_principals("acme", BOB)  # past the bound: ana's set leaves
    await access_scope.reader_principals("acme", BOB)
    assert naming.await_count == 2
    await access_scope.reader_principals("acme", ANA)
    assert naming.await_count == 3
    access_scope.reset()


def test_the_bot_principals_are_its_mapped_emails_and_groups_never_an_owner() -> None:
    mappings = {
        KEY: Mapped(frozenset({"helper@example.com"}), frozenset({"eng"})),
        (MIRROR, OTHER): Mapped(groups=frozenset({"dir-eng"})),
    }
    found = access_scope.bot_principals(mappings)
    assert found == _keys("anyone", "e:helper@example.com", f"g:{SID}:eng", f"g:{OTHER}:dir-eng")


def test_the_shown_sources_are_those_a_plan_reads_as_opted_in() -> None:
    plan = ReadPlan("acme", opted_in=frozenset({KEY, ("acl-other", OTHER), (MIRROR, "bad")}))
    assert access_scope.shown_sources(plan, MIRROR) == {SRC}


async def test_the_upstream_groups_read_names_no_cap_and_is_a_sequential_decision() -> None:
    seen: list[tuple[str, dict[str, Any], bool, bool]] = []

    class Recording:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> Any:
            seen.append((sql, params, ch.decision_reads_var.get(), ch.sequential_reads_active()))
            return [{"source_id": SID, "group": "eng"}]

    found = await group_members.groups_naming(
        "acme", ["Ana@Example.com"], ch=cast(Any, Recording())
    )
    assert found == [(SID, "eng")]
    ((sql, params, decision, sequential),) = seen
    assert decision and sequential and "LIMIT" not in sql
    assert params["emails"] == ["ana@example.com"]
    assert await group_members.groups_naming("acme", [], ch=cast(Any, Recording())) == []
    assert len(seen) == 1


@needs_ch
async def test_the_upstream_groups_read_on_clickhouse_local() -> None:
    def row(source: str, group: str, members: list[str], deleted: bool = False) -> str:
        quoted = ", ".join(f"'{m}'" for m in members)
        return (
            f"('acme', 'ns', '{source}', '{group}', '', [{quoted}], "
            f"'2026-01-01 00:00:00', {str(deleted).lower()}, 1)"
        )

    local = clickhouse_local.LocalCH(
        clickhouse_local.ddl("knowledge_group_members"),
        "INSERT INTO loom.knowledge_group_members VALUES "
        + ", ".join(
            [
                row(SID, "eng", [" Ana@Example.com "]),
                row(SID, "gone", ["ana@example.com"], deleted=True),
                row(SID, CAP_GROUP, ["ana@example.com"]),
                row(DIRECT_SOURCE_ID, "dir-eng", ["ana@example.com"]),
                row(ORG_SOURCE_ID, "dir-eng", ["ana@example.com"]),
                row(OTHER, "ops", ["bob@other.org"]),
            ]
        ),
    )
    found = await group_members.groups_naming("acme", ["ana@example.com"], ch=cast(Any, local))
    assert sorted(found) == sorted([(SID, "eng"), (ORG_SOURCE_ID, "dir-eng")])


@needs_ch
async def test_the_upstream_groups_read_skips_the_rows_that_name_no_reader(
    tmp_path: Path,
) -> None:
    sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    class Sent:
        async def query_all(
            self, sql: str, params: dict[str, Any], *, settings: dict[str, Any], **_: Any
        ) -> Any:
            sent.append((sql, params, settings))
            return []

    # The table as it stood before the migration, which adds the index.
    table = clickhouse_local.ddl("knowledge_group_members")
    before = re.sub(r",\n    INDEX members_spelled_bloom [^\n]*", "", table)
    assert before != table
    # An org of 200,000 groups, one of which names the reader, in one part of 25 granules.
    clickhouse_local.run(
        [
            before,
            *clickhouse_local.migration("485_group_members_by_member.sql"),
            "INSERT INTO loom.knowledge_group_members SELECT 'acme', 'ns', 's', "
            "leftPad(toString(number), 6, '0'), '', "
            "[concat('u', toString(number), '@example.com'), 'x@other.org'], "
            "'2026-01-01 00:00:00', false, 1 FROM numbers(200000)",
            "INSERT INTO loom.knowledge_group_members VALUES ('acme', 'ns', 's', '100000', '', "
            "[' Ana@Example.com '], '2026-01-01 00:00:00', false, 2)",
            "OPTIMIZE TABLE loom.knowledge_group_members FINAL",
        ],
        "SELECT 1",
        path=tmp_path,
    )
    await group_members.groups_naming("acme", ["ana@example.com"], ch=cast(Any, Sent()))
    ((sql, params, settings),) = sent
    rows, read = clickhouse_local.rows_read(sql, params, path=tmp_path, settings=settings)
    assert rows == [{"source_id": "s", "group": "100000"}]
    # The granule the index keeps and the neighbours FINAL reads it with, for a newer
    # version in another part (`use_skip_indexes_if_final_exact_mode`).
    assert read <= 4 * 8192


# -- the shard's statements, on clickhouse-local -----------------------------------------


def _content_ddl(*tables: str) -> list[str]:
    text = (clickhouse_local.ROOT / "schemas" / "content_schema.sql").read_text()
    text = text.replace("{free_entries_to_lower_merges}", "8")
    found = {}
    for part in text.split("\nCREATE TABLE ")[1:]:
        found[part.split("\n", 1)[0]] = "CREATE TABLE " + part.split(";", 1)[0]
    return [found[t] for t in tables]


def _literal(value: Any) -> str:
    if isinstance(value, bytes):
        return f"unhex('{value.hex()}')"
    if isinstance(value, UUID):
        return f"toUUID('{value}')"
    if isinstance(value, bool | int):
        return str(int(value))
    if isinstance(value, datetime):
        return f"toDateTime64('{value:%Y-%m-%d %H:%M:%S}', 3)"
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_literal(v) for v in value) + "]"
    text = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return f"'{text}'"


class LocalShard:
    """A content shard's tables on clickhouse-local kept under `path`, as the shard's
    client: `query_all`."""

    TABLES = ("access_groups", "access_members", "heads", "pass_sets")

    def __init__(self, path: Path) -> None:
        self.path = path
        clickhouse_local.run(["USE loom", *_content_ddl(*self.TABLES)], "SELECT 1", path=path)

    def run(self, statement: str) -> None:
        clickhouse_local.run(["USE loom", statement], "SELECT 1", path=self.path)

    def insert(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        if not rows:
            return
        columns = list(rows[0])
        values = ", ".join("(" + ", ".join(_literal(r[c]) for c in columns) + ")" for r in rows)
        self.run(f"INSERT INTO {table} ({', '.join(columns)}) VALUES {values}")

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        settings: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        return clickhouse_local.run(["USE loom"], sql, params, path=self.path, settings=settings)

    def intern(
        self,
        interned: groups.Interned,
        bucket: int,
        *,
        org_id: int = ORG_ID,
        ns_id: int = MIRROR_ID,
    ) -> None:
        names = {"org": f"org-{org_id}", "namespace": f"ns-{ns_id}"}
        self.insert("access_groups", store.group_rows(org_id, ns_id, bucket, interned, **names))
        self.insert("access_members", store.member_rows(org_id, ns_id, interned, **names))

    def head(self, doc: int, group: bytes, **kw: Any) -> None:
        self.insert("heads", [head_row(doc, group, **kw)])

    def served(self, where: str, params: dict[str, Any]) -> set[int]:
        rows = clickhouse_local.run(
            ["USE loom"],
            f"SELECT hex(h.doc_key) AS doc FROM heads AS h FINAL WHERE {where or '1'}",
            params,
            path=self.path,
        )
        return {int(r["doc"], 16) for r in rows}


def head_row(
    doc: int,
    group: bytes,
    *,
    org_id: int = ORG_ID,
    ns_id: int = MIRROR_ID,
    uri: str = "",
    tags: tuple[str, ...] = (),
    version: int = 1,
) -> dict[str, Any]:
    return {
        "org_id": org_id,
        "ns_id": ns_id,
        "doc_key": doc.to_bytes(16, "big"),
        "content_version": 1,
        "head_version": version,
        "state": "live",
        "org": f"org-{org_id}",
        "namespace": f"ns-{ns_id}",
        "writer_bucket": 0,
        "source_uri": uri or f"doc-{doc}",
        "access_group": group,
        "tags": list(tags),
    }


@pytest.fixture
def shard(tmp_path: Path) -> LocalShard:
    return LocalShard(tmp_path)


@needs_ch
async def test_a_restart_or_a_take_interns_above_the_largest_index_and_reissues_none(
    shard: LocalShard,
) -> None:
    one, two, three = _three()
    client: Any = shard
    assert await store.largest_index(client, ORG_ID, MIRROR_ID, 2) is None
    first = groups.intern([one, two], bucket=2, stored={}, largest=None)
    shard.intern(first, 2)
    # Bucket 3 interns one of them too, from its own range.
    shard.intern(groups.intern([two], bucket=3, stored={}, largest=None), 3)
    # The next holder of bucket 2's lease reads what the shard holds.
    largest = await store.largest_index(client, ORG_ID, MIRROR_ID, 2)
    stored = await store.stored_indexes(client, ORG_ID, MIRROR_ID, 2, [two.id, three.id])
    assert largest == groups.index_range(2).start + 1
    assert stored == {two.id: groups.index_range(2).start + 1}
    second = groups.intern([two, three], bucket=2, stored=stored, largest=largest)
    shard.intern(second, 2)
    issued = clickhouse_local.run(
        ["USE loom"], "SELECT bucket, group_index FROM access_groups FINAL", path=shard.path
    )
    assert len({(r["bucket"], r["group_index"]) for r in issued}) == len(issued) == 4
    assert await store.largest_index(client, ORG_ID, MIRROR_ID, 2) == second.largest
    assert await store.stored_indexes(client, ORG_ID, MIRROR_ID, 2, []) == {}


@needs_ch
async def test_the_stored_lists_of_the_groups_a_namespace_holds(shard: LocalShard) -> None:
    access = _list(emails=("ana@example.com",))
    group = groups.list_group(MIRROR_ID, SRC, access)
    wide = groups.namespace_group(NS_ID, OTHER_SRC)
    shard.intern(groups.intern([group], bucket=0, stored={}, largest=None), 0)
    shard.intern(groups.intern([wide], bucket=1, stored={}, largest=None), 1, ns_id=NS_ID)
    client: Any = shard
    assert await store.lists(client, ORG_ID, MIRROR_ID, [group.id, wide.id]) == {
        group.id: StoredList(SRC, to_json(access), False)
    }
    assert await store.lists(client, ORG_ID, NS_ID, [wide.id]) == {
        wide.id: StoredList(OTHER_SRC, "", True)
    }
    assert await store.lists(client, ORG_ID + 1, MIRROR_ID, [group.id]) == {}


@needs_ch
async def test_a_batch_of_more_groups_than_one_field_holds_reads_every_one(
    shard: LocalShard,
) -> None:
    many = [
        groups.list_group(MIRROR_ID, SRC, _list(emails=(f"u{n}@example.com",)))
        for n in range(2_500)
    ]
    interned = groups.intern(many, bucket=0, stored={}, largest=None)
    shard.intern(interned, 0)
    ids = [g.id for g in many]
    assert not ch_params.fits(ids)
    client: Any = shard
    assert await store.stored_indexes(client, ORG_ID, MIRROR_ID, 0, ids) == dict(interned.indexes)
    assert set(await store.lists(client, ORG_ID, MIRROR_ID, ids)) == set(ids)


@needs_ch
async def test_a_stored_group_is_read_whole_by_key_with_the_keyed_settings(
    shard: LocalShard, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = groups.list_group(MIRROR_ID, SRC, _list(emails=("ana@example.com", "bob@other.org")))
    other = groups.list_group(MIRROR_ID, SRC, _list(emails=("cy@example.com",)))
    shard.intern(groups.intern([team, other], bucket=0, stored={}, largest=None), 0)
    # Another bucket's row of the same group adds no member.
    shard.intern(groups.intern([team], bucket=1, stored={}, largest=None), 1)
    sent: list[dict[str, Any] | None] = []
    real = shard.query_all

    async def recorded(sql: str, params: Any = None, settings: Any = None) -> Any:
        sent.append(settings)
        return await real(sql, params, settings)

    monkeypatch.setattr(shard, "query_all", recorded)
    client: Any = shard
    missing = b"\x09" * 16
    assert await store.stored_groups(client, ORG_ID, MIRROR_ID, [team.id, missing]) == {
        team.id: team
    }
    assert sent == [ch.SHARD_KEYED_READ] * 2
    assert await store.stored_groups(client, ORG_ID, MIRROR_ID, [missing]) == {}


@needs_ch
async def test_the_groups_a_bitmap_rebuild_reads_are_a_sources_and_a_principals(
    shard: LocalShard,
) -> None:
    ana, bob = groups.principal_id("e:ana@example.com"), groups.principal_id("e:bob@other.org")
    team = groups.list_group(MIRROR_ID, SRC, _list(emails=("ana@example.com", "bob@other.org")))
    solo = groups.list_group(MIRROR_ID, OTHER_SRC, _list(emails=("bob@other.org",)))
    apart = groups.list_group(MIRROR_ID, OTHER_SRC, _list(emails=("cy@example.com",)))
    first = groups.intern([team, solo, apart], bucket=0, stored={}, largest=None)
    second = groups.intern([team], bucket=1, stored={}, largest=None)
    shard.intern(first, 0)
    shard.intern(second, 1)
    client: Any = shard

    async def found(sources: Any, principals: Any) -> set[tuple[bytes, int, tuple[bytes, ...]]]:
        held = await store.groups_holding(
            client, ORG_ID, MIRROR_ID, sources=sources, principals=principals
        )
        return {(g.id, index, tuple(m.principal for m in g.members)) for g, index in held}

    # Every group of a source, at each bucket's index, with no member but those asked for.
    assert await found({SRC}, set()) == {
        (team.id, first.indexes[team.id], ()),
        (team.id, second.indexes[team.id], ()),
    }
    # Every group naming a principal, with that principal alone among its members.
    assert await found(set(), {ana}) == {
        (team.id, first.indexes[team.id], (ana,)),
        (team.id, second.indexes[team.id], (ana,)),
    }
    assert {g for g, _, _ in await found({OTHER_SRC}, {bob})} == {team.id, solo.id, apart.id}
    assert await found(set(), set()) == set()


@needs_ch
async def test_a_group_unreferenced_at_two_passes_a_day_apart_is_deleted(
    shard: LocalShard,
) -> None:
    kept, unheaded, headed_later, headed_first = (
        groups.list_group(MIRROR_ID, SRC, _list(emails=(f"{n}@example.com",)))
        for n in ("a", "b", "c", "d")
    )
    batch = [kept, unheaded, headed_later, headed_first]
    shard.intern(groups.intern(batch, bucket=0, stored={}, largest=None), 0)
    shard.head(1, kept.id)
    shard.head(4, headed_first.id)
    client: Any = shard
    found = await store.unreferenced_now(client, ORG_ID, MIRROR_ID, limit=10)
    assert sorted(found) == sorted([unheaded.id, headed_later.id])
    recorded = store.record_rows(ORG_ID, MIRROR_ID, 1, found, org="org-3", namespace="ns-8")
    # A recent record: `pass_sets` drops a row 30 days after its insert.
    recorded_at = datetime.now(UTC).replace(microsecond=0)
    shard.insert("pass_sets", [{**r, "ins_time": recorded_at} for r in recorded])
    # Between the passes a batch lands heads of one group, and an erasure purges the
    # head of another, which the first pass saw referenced.
    shard.head(3, headed_later.id)
    shard.run(f"DELETE FROM heads WHERE doc_key = unhex('{(4).to_bytes(16, 'big').hex()}')")
    soon = recorded_at + store.PASSES_APART - timedelta(minutes=1)
    assert await store.unreferenced(client, ORG_ID, MIRROR_ID, record=1, now=soon, limit=10) == []
    later = recorded_at + store.PASSES_APART
    assert await store.unreferenced(client, ORG_ID, MIRROR_ID, record=1, now=later, limit=10) == [
        unheaded.id
    ]
    # Another run's record, or another namespace, names nothing here.
    assert await store.unreferenced(client, ORG_ID, MIRROR_ID, record=2, now=later, limit=10) == []
    assert await store.unreferenced(client, ORG_ID, NS_ID, record=1, now=later, limit=10) == []


def _scope(
    principals: frozenset[bytes], *namespaces: int, ordinary: Iterable[int] = ()
) -> AccessScope:
    return AccessScope(principals, {ns: HeadTerms() for ns in namespaces}, frozenset(ordinary))


CANDIDATES = "SELECT access_group FROM heads"


@needs_ch
async def test_the_access_term_passes_a_reader_its_groups_name_and_no_other(
    shard: LocalShard,
) -> None:
    ana = groups.principals(subject="ana", emails=["ana@example.com"], domains=["example.com"])
    bob = groups.principals(subject="bob", emails=["bob@other.org"], domains=["other.org"])
    named = groups.list_group(MIRROR_ID, SRC, _list(emails=("ana@example.com",)))
    org_wide = groups.list_group(MIRROR_ID, SRC, _list(domains=("example.com",)))
    unread = groups.list_group(MIRROR_ID, SRC, AccessList(unread=True))
    wide = groups.namespace_group(NS_ID, OTHER_SRC)
    zero = groups.namespace_group(NS_ID, NIL_SOURCE)
    shard.intern(groups.intern([named, org_wide, unread], bucket=0, stored={}, largest=None), 0)
    shard.intern(groups.intern([wide, zero], bucket=0, stored={}, largest=None), 0, ns_id=NS_ID)
    # Org 4 on the same pooled shard: the same namespace number and the same list.
    shard.intern(groups.intern([named], bucket=0, stored={}, largest=None), 0, org_id=4)
    shard.head(1, named.id)
    shard.head(2, org_wide.id)
    shard.head(3, unread.id)
    shard.head(4, GROUP_ZERO)  # a mirrored head with no group
    shard.head(5, b"\x07" * 16)  # a group the shard does not hold
    shard.head(6, wide.id, ns_id=NS_ID)
    shard.head(7, GROUP_ZERO, ns_id=NS_ID)
    shard.head(8, named.id, org_id=4)

    def served(principals: frozenset[bytes], org_id: int = ORG_ID, **kw: Any) -> set[int]:
        params: dict[str, Any] = {}
        scope = _scope(principals, MIRROR_ID, NS_ID, ordinary=[NS_ID])
        where = store.access_sql(params, scope, org_id=org_id, groups=CANDIDATES, **kw)
        return shard.served(where, params)

    assert served(ana) == {1, 6, 7}
    assert served(ana, fetch=True) == {1, 2, 6, 7}  # the org-wide copy, by address only
    assert served(ana, shown=[SRC]) == {1, 2, 6, 7}  # its source shows org-wide copies now
    assert served(ana, shown=[OTHER_SRC]) == {1, 6, 7}
    assert served(bob, fetch=True) == {6, 7}
    assert served(ana, org_id=4) == {8}
    assert served(bob, org_id=4) == set()
    # A mirror namespace alone: no namespace-wide group passes, group 0 included.
    params: dict[str, Any] = {}
    where = store.access_sql(params, _scope(ana, MIRROR_ID), org_id=ORG_ID, groups=CANDIDATES)
    assert shard.served(where, params) == {1}
    # A narrowing writes one head row for the same version: the next statement refuses.
    shard.head(1, org_wide.id, version=2)
    assert served(ana) == {6, 7}


@needs_ch
async def test_the_access_term_passes_every_list_mains_check_admits(
    evidence: Evidence, shard: LocalShard
) -> None:
    """The superset table through `access_sql` itself: each variant's lists interned in a
    namespace of its own on one shard, one statement per reader and mode, which passes
    exactly the lists whose members name the reader, and so every list `allows` admits
    (for search, every one `discoverable` shows too)."""
    spaces = {variant: MIRROR_ID + n for n, variant in enumerate(VARIANTS)}
    heads: dict[int, tuple[str, str]] = {}
    rows = []
    for variant, ns_id in spaces.items():
        classified = VARIANTS[variant][1]
        batch = [
            groups.list_group(ns_id, SRC, _read(variant, name), classified=classified)
            for name in LISTS
        ]
        shard.intern(groups.intern(batch, bucket=0, stored={}, largest=None), 0, ns_id=ns_id)
        for name, group in zip(LISTS, batch, strict=True):
            heads[len(heads) + 1] = (variant, name)
            rows.append(head_row(len(heads), group.id, ns_id=ns_id))
    shard.insert("heads", rows)
    for reader in READERS:
        # A reader's principals depend on no source's evidence.
        held = await access_scope.plan_principals(_plan("source", reader)[0])
        for variant, ns_id in spaces.items():
            shown = access_scope.shown_sources(_plan(variant, reader)[0], MIRROR)
            for fetch in (True, False):
                params: dict[str, Any] = {}
                where = store.access_sql(
                    params,
                    _scope(held, ns_id),
                    org_id=ORG_ID,
                    groups=CANDIDATES,
                    fetch=fetch,
                    shown=shown,
                )
                passed = shard.served(where, params)
                for doc, (of, name) in heads.items():
                    if of != variant:
                        continue
                    found = await _judged(variant, reader, name)
                    case = (variant, reader, name, fetch)
                    assert (doc in passed) == found["join fetch" if fetch else "join search"], case
                    assert doc in passed or not found["allows" if fetch else "shown"], case


@needs_ch
async def test_a_reader_with_more_principals_than_one_field_holds_is_matched_on_each(
    shard: LocalShard,
) -> None:
    upstream = [(SID, f"team-{n}") for n in range(3_000)]
    reader = groups.principals(subject="ana", emails=["ana@example.com"], groups=upstream)
    first = groups.list_group(MIRROR_ID, SRC, _list(groups=("team-0",)))
    last = groups.list_group(MIRROR_ID, SRC, _list(groups=("team-2999",)))
    other = groups.list_group(MIRROR_ID, SRC, _list(groups=("team-3000",)))
    shard.intern(groups.intern([first, last, other], bucket=0, stored={}, largest=None), 0)
    shard.head(1, first.id)
    shard.head(2, last.id)
    shard.head(3, other.id)
    params: dict[str, Any] = {}
    where = store.access_sql(params, _scope(reader, MIRROR_ID), org_id=ORG_ID, groups=CANDIDATES)
    bound = [v for k, v in params.items() if k.startswith("ag_principals")]
    assert len(bound) > 1
    assert all(ch_params.fits(v) for v in bound)
    assert sorted(p for v in bound for p in v) == sorted(reader)
    assert shard.served(where, params) == {1, 2}


# -- withholding -------------------------------------------------------------------------

NAMES = {"docs": NS_ID, "team": 9}
ROWS: list[tuple[str, str, tuple[str, ...]]] = [
    ("docs", f"{assigned_prefix(SID)}a", ()),
    ("docs", f"{assigned_prefix(SID)}b", ("source:wiki",)),
    ("docs", f"{assigned_prefix(OTHER)}c", ()),
    ("docs", f"source-doc:{SID}", ()),
    ("docs", "source-doc:short", ()),
    ("docs", "https://wiki/page", ("source:wiki",)),
    ("docs", "notes/direct", ("source:wiki", "draft")),
    ("docs", "notes/other", ("source:notes",)),
    ("docs", "notes/plain", ()),
    ("team", f"{assigned_prefix(SID)}d", ()),
    ("team", "https://wiki/team", ("source:wiki",)),
    ("team", "notes/plain", ("draft",)),
]
WITHHELD = {
    "nothing": Withheld(),
    "worker past its bound": Withheld(pairs=frozenset({("docs", SID)})),
    "stamps unread": Withheld(unread=frozenset({"docs"})),
    "native withhold": Withheld(org="acme", tagged=frozenset({("docs", "source:wiki")})),
    "cards unread": Withheld(org="acme", unread_native=frozenset({"team"})),
    "clocks unread": Withheld(
        org="acme",
        tagged=frozenset({("docs", "source:wiki")}),
        unread_clocks=frozenset({"docs"}),
    ),
    "all at once": Withheld(
        pairs=frozenset({("team", SID), ("docs", OTHER)}),
        unread=frozenset({"team"}),
        org="acme",
        tagged=frozenset({("docs", "source:notes")}),
        unread_native=frozenset({"team"}),
    ),
}


@needs_ch
@pytest.mark.parametrize("case", list(WITHHELD))
async def test_the_withholding_terms_leave_out_what_main_leaves_out(
    shard: LocalShard, case: str
) -> None:
    held = WITHHELD[case]
    for n, (namespace, uri, tags) in enumerate(ROWS):
        shard.head(n, GROUP_ZERO, ns_id=NAMES[namespace], uri=uri, tags=tags)
    scope = AccessScope(frozenset(), {ns_id: held.head_terms(ns) for ns, ns_id in NAMES.items()})
    params: dict[str, Any] = {}
    where = store.withheld_sql(params, scope)
    expected = {
        n
        for n, (namespace, uri, tags) in enumerate(ROWS)
        if not held.hides_address(namespace, uri, tags=tags)
    }
    assert shard.served(where, params) == expected
    assert (where == "") == (not held)


@needs_ch
async def test_withheld_pairs_and_tags_past_one_field_take_more_parameters(
    shard: LocalShard,
) -> None:
    many = [str(UUID(int=n)) for n in range(1, 3_001)]
    held = Withheld(
        pairs=frozenset(("docs", s) for s in many),
        org="acme",
        tagged=frozenset(("docs", f"source:{s}") for s in many),
    )
    rows = {
        1: (f"{assigned_prefix(many[-1])}x", ()),
        2: ("https://wiki/page", (f"source:{many[-1]}",)),
        3: (f"{assigned_prefix(OTHER)}x", ()),
        4: ("notes/plain", ("source:other",)),
    }
    for n, (uri, tags) in rows.items():
        shard.head(n, GROUP_ZERO, ns_id=NS_ID, uri=uri, tags=tags)
    scope = AccessScope(frozenset(), {NS_ID: held.head_terms("docs")})
    params: dict[str, Any] = {}
    where = store.withheld_sql(params, scope)
    for name in ("wh_pairs", "wh_tagged"):
        bound = [v for k, v in params.items() if k.startswith(name)]
        assert len(bound) > 1 and all(ch_params.fits(v) for v in bound), name
    kept = {n for n, (uri, tags) in rows.items() if not held.hides_address("docs", uri, tags=tags)}
    assert shard.served(where, params) == kept == {3, 4}


def test_head_terms_and_the_withheld_sources_the_vector_leg_subtracts() -> None:
    held = Withheld(
        pairs=frozenset({("docs", SID), ("docs", "not-a-source-id"), ("team", OTHER)}),
        unread=frozenset({"team"}),
        org="acme",
        tagged=frozenset({("docs", "source:wiki")}),
        unread_native=frozenset({"docs"}),
    )
    docs = held.head_terms("docs")
    assert docs == HeadTerms(
        copy_sources=frozenset({SID, "not-a-source-id"}),
        tags=frozenset({"source:wiki"}),
        any_source_tag=True,
    )
    assert held.head_terms("team") == HeadTerms(copy_sources=frozenset({OTHER}), copies=True)
    scope = AccessScope(frozenset(), {NS_ID: docs})
    assert scope.withheld_sources(NS_ID) == {SRC} and scope.withheld_sources(9) == frozenset()


STRICT_URIS = {
    "copies": [f"{assigned_prefix(SID)}a"],
    "native": ["https://wiki/page"],
    "both": [f"{assigned_prefix(SID)}a", "https://wiki/page"],
}
# case of WITHHELD -> the addresses asked for -> the one namespace that refuses them.
STRICT_REFUSED = {
    "stamps unread": {"copies": "docs", "both": "docs"},
    "cards unread": {"native": "team", "both": "team"},
    "clocks unread": {"native": "docs", "both": "docs"},
    "all at once": {"copies": "team", "native": "team", "both": "team"},
}


@pytest.mark.parametrize("case", list(WITHHELD))
@pytest.mark.parametrize("uris", list(STRICT_URIS))
async def test_a_strict_caller_is_refused_in_the_namespaces_whose_state_was_not_read(
    monkeypatch: pytest.MonkeyPatch, case: str, uris: str
) -> None:
    monkeypatch.setattr(documents, "tags_of", AsyncMock(return_value={}))
    held = WITHHELD[case]
    expected = STRICT_REFUSED.get(case, {}).get(uris, "")
    for namespace in NAMES:
        try:
            await copy_freshness.kept(held, "acme", namespace, STRICT_URIS[uris], strict=True)
        except StampsUnread:
            refused = True
        else:
            refused = False
        assert refused == (namespace == expected)
        assert held.refuses(namespace, STRICT_URIS[uris]) == refused
        # A statement that has not read its rows yet may meet either kind of address.
        assert held.refuses(namespace) >= refused


@pytest.mark.parametrize(
    ("held", "refused"),
    [
        (Withheld(unread=frozenset({"docs"})), True),  # stamps
        (Withheld(org="acme", unread_native=frozenset({"docs"})), True),  # withhold cards
        (Withheld(org="acme", unread_clocks=frozenset({"docs"})), True),  # registrations, clocks
        (Withheld(pairs=frozenset({("docs", SID)})), False),  # read, and past its bound
        (Withheld(org="acme", tagged=frozenset({("docs", "source:wiki")})), False),
    ],
)
async def test_access_scope_refuses_a_strict_caller_each_case_apart(
    monkeypatch: pytest.MonkeyPatch, held: Withheld, refused: bool
) -> None:
    monkeypatch.setattr(copy_freshness, "withheld", AsyncMock(return_value=held))
    namespaces = {"docs": NS_ID, MIRROR: MIRROR_ID}
    if refused:
        with pytest.raises(StampsUnread):
            await access_scope.shard_scope("acme", namespaces, frozenset(), strict=True)
    else:
        await access_scope.shard_scope("acme", namespaces, frozenset(), strict=True)
    # Served less, not refused, when not strict.
    scope = await access_scope.shard_scope("acme", namespaces, frozenset())
    assert scope.terms[NS_ID] == held.head_terms("docs")


async def test_a_strict_fetch_is_refused_only_for_the_addresses_it_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = Withheld(unread=frozenset({"docs"}))
    monkeypatch.setattr(copy_freshness, "withheld", AsyncMock(return_value=held))
    native = {"docs": ["https://wiki/page"]}
    await access_scope.shard_scope(
        "acme", {"docs": NS_ID}, frozenset(), strict=True, fetched=native
    )
    with pytest.raises(StampsUnread):
        await access_scope.shard_scope(
            "acme", {"docs": NS_ID}, frozenset(), strict=True, fetched={"docs": STRICT_URIS["both"]}
        )


async def test_the_scope_cuts_the_audience_and_names_the_ordinary_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    withheld = AsyncMock(return_value=Withheld())
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    principals = groups.principals()
    # The cut namespace's derived shadow goes with it, as main's `hides_address` cuts it.
    asked = {"docs": NS_ID, MIRROR: MIRROR_ID, "team": 9, "team~derived": 10, "docs~derived": 11}
    scope = await access_scope.shard_scope("acme", asked, principals, audience=["team"])
    assert scope == AccessScope(
        principals,
        {NS_ID: HeadTerms(), MIRROR_ID: HeadTerms(), 11: HeadTerms()},
        frozenset({NS_ID, 11}),
    )
    withheld.assert_awaited_once_with("acme", ["acl-" + "2" * 24, "docs", "docs~derived"])
