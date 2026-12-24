"""A source's profile drives the links a derive writes of its items, and a move writes the
aliases that resolve an item's earlier addresses. A defect these fail on: a field rule
stored under its inverse spelling, an unchanged item that writes again, a profile change
that leaves items current under the old profile, a move alias written after the fetch
or without the moves before it, and a derive under a profile that cannot be read."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.knowledge.app import item_links_write, source_profile, source_sync
from server.knowledge.app.item_links_write import on_wave
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store.documents import DocumentRow
from tests.unit.test_item_links_write import (
    MIRROR_SOURCE,
    MIRRORED,
    NS,
    ORG,
    SID,
    Store,
    copy_of,
    doc,
    stored,
)
from tests.unit.test_item_links_write import contributing as contributing  # the fixture
from tests.unit.test_item_links_write import links as links  # the fixture
from tests.unit.test_item_links_write import mirrored as mirrored  # the fixture
from tests.unit.test_knowledge_source_sync import DOCS, REV1, _file, _stored, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

ISSUE = "https://tracker.example.com/acme/41"
CHANGE = "https://code.example.com/acme/app/changes/9"
SOURCE = KnowledgeSource(ORG, NS, "docs", "gdrive", "id-docs")
FIXED_BY = {"id": "fixed_by", "field": "fixed_by", "relation": "fixed_by"}


def _profile(
    store: Store, version: int = 1, *, source: KnowledgeSource = SOURCE, **keys: Any
) -> None:
    """The live profile rows of `source` (the `docs` source), replacing any before."""
    p = SourceProfile.model_validate(keys)
    store.registered[(source.namespace, source.name)] = source.source_id
    store.profiles = [
        {
            "namespace": source.namespace,
            "source_name": source.name,
            "source_id": source.source_id,
            "kind": kind,
            "rule_id": rule_id,
            "value": json.dumps(value),
            "version": version,
        }
        for kind, rule_id, value in profiles.encode(p, version, extra={})
    ]


def _issue(**metadata: Any) -> DocumentRow:
    row = doc(ISSUE, content=f"Reported after {CHANGE}/deploy shipped.")
    return row.model_copy(update={"metadata": json.dumps(metadata)})


async def test_fixed_by_field_stores_change_fixes_issue(links: Store) -> None:
    _profile(links, links=[FIXED_BY], trust=[{"id": "own", "rule": "fixed_by"}])
    await on_wave([stored(_issue(fixed_by=CHANGE))])
    row = links.live(ISSUE)[("field:fixed_by", "fixes", ISSUE)]
    assert (row["from_address"], row["to_address"]) == (CHANGE, ISSUE)
    assert (row["authority"], row["authority_rule"]) == ("strong", "own")
    assert ("stated:text", "references", f"{CHANGE}/deploy") in links.live(ISSUE)


async def test_a_later_source_of_the_name_derives_under_the_defaults(links: Store) -> None:
    """Profile rows an earlier source of the name left are not the registered source's:
    its items derive under the defaults, so no field rule of the earlier one writes."""
    _profile(links, version=3, links=[FIXED_BY], trust=[{"id": "own", "rule": "fixed_by"}])
    links.registered[(NS, "docs")] = "id-docs-later"
    await on_wave([stored(_issue(fixed_by=CHANGE))])
    assert {asserter for asserter, *_ in links.live(ISSUE)} == {"stated:text"}
    record = links.record(ISSUE)
    assert record is not None and record["profile_version"] == 0


async def test_a_mirrored_copy_reads_its_profile_by_its_registration_id(
    links: Store, mirrored: list[str]
) -> None:
    """A mirrored copy's registration was found by its id, so its profile rows are matched
    to that id with no read of the registry by name."""
    _profile(links, version=2, source=MIRROR_SOURCE, links=[FIXED_BY])
    await on_wave([stored(copy_of(MIRRORED, SID, "drive"))])
    record = links.record(MIRRORED, "acl-1")
    assert record is not None and record["profile_version"] == 2
    assert links.kind_reads == []


async def test_resync_of_unchanged_item_writes_no_link_alias_or_record(links: Store) -> None:
    _profile(links, links=[FIXED_BY])
    row = _issue(fixed_by=CHANGE)
    await on_wave([stored(row)])
    mark = links.mark()
    await on_wave([stored(row)])
    assert links.since(mark) == []


async def test_the_record_holds_the_profile_version_and_class_digest(links: Store) -> None:
    _profile(links, version=4, links=[FIXED_BY])
    await on_wave([stored(_issue(fixed_by=CHANGE))])
    record = links.record(ISSUE)
    assert record is not None and record["profile_version"] == 4
    wanted = profiles.class_digests(
        SourceProfile.model_validate({"links": [FIXED_BY]}), item_links_write.derive_classes()
    )
    # with the `text` part every derive stamps, whatever the served-text gate reads
    assert record["profile_digest"] == profiles.digest_text(profiles.with_text(wanted, True))


async def test_profile_change_rederives_on_next_pass_without_fetch(links: Store) -> None:
    _profile(links, links=[FIXED_BY])
    row = _issue(fixed_by=CHANGE)
    await on_wave([stored(row)])
    copies = [{"source_uri": ISSUE, "revision": "1"}]
    await item_links_write.behind(SOURCE, copies)
    assert "links_behind" not in copies[0]
    _profile(links, version=2, links=[], link_edges=False)
    await item_links_write.behind(SOURCE, copies)
    assert copies[0]["links_behind"] == "1"
    await on_wave([stored(row)])  # the catch-up's derive, from the stored row
    assert links.live(ISSUE) == {}
    again = [{"source_uri": ISSUE, "revision": "1"}]
    await item_links_write.behind(SOURCE, again)
    assert "links_behind" not in again[0]


async def test_a_derive_under_another_builds_classes_marks_nothing_behind(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile(links, links=[FIXED_BY])
    await on_wave([stored(_issue(fixed_by=CHANGE))])
    monkeypatch.setattr(item_links_write, "_CONTRIBUTORS", ())
    copies = [{"source_uri": ISSUE, "revision": "1"}]
    await item_links_write.behind(SOURCE, copies)
    assert "links_behind" not in copies[0]


A, B, C = (f"https://tracker.example.com/acme/{n}" for n in ("a", "b", "c"))


@pytest.fixture
def heads(monkeypatch: pytest.MonkeyPatch) -> dict[str, DocumentRow]:
    """The stored rows a move reads the old item's identity from, by address."""
    held: dict[str, DocumentRow] = {}

    async def head_columns(
        org: str, ns: str, uris: list[str], columns: Any, **_: Any
    ) -> dict[str, Any]:
        return {u: {c: getattr(held[u], c) for c in columns} for u in uris if u in held}

    monkeypatch.setattr(item_links_write.documents_store, "head_columns", head_columns)
    return held


async def test_move_carries_older_moves(links: Store, heads: dict[str, DocumentRow]) -> None:
    heads[A] = doc(A)
    await on_wave([stored(heads[A])])
    await item_links_write.record_move(SOURCE, A, B)
    assert links.live_alias_reasons(B) == {A: "moved"}
    heads[B] = doc(B)
    await on_wave([stored(heads[B])])  # the derive keeps the moved alias
    assert links.live_alias_reasons(B) == {A: "moved", B: "lookup_form"}
    await item_links_write.record_move(SOURCE, B, C)
    assert links.live_alias_reasons(C) == {A: "moved", B: "moved"}
    moved = [r for r in links.newest_aliases().values() if r["owner_uri"] == C]
    assert {r["user_id"] for r in moved} == {"ada@example.com"}  # the item's identity
    assert {r["canonical_address"] for r in moved} == {C}


async def test_a_move_back_names_no_alias_to_itself(
    links: Store, heads: dict[str, DocumentRow]
) -> None:
    heads[A], heads[B] = doc(A), doc(B)
    await item_links_write.record_move(SOURCE, A, B)
    await item_links_write.record_move(SOURCE, B, A)
    assert links.live_alias_reasons(A) == {B: "moved"}


async def test_move_aliases_carry_the_old_rows_identity_with_no_lookup_alias(
    links: Store, heads: dict[str, DocumentRow]
) -> None:
    """An item stored before the link writers' gate holds no lookup alias: the aliases
    still go with its user."""
    heads[A] = doc(A).model_copy(update={"user_id": "bo@example.com", "session_id": "s9"})
    await item_links_write.record_move(SOURCE, A, B)
    (moved,) = [r for r in links.newest_aliases().values() if r["owner_uri"] == B]
    assert (moved["user_id"], moved["session_id"], moved["agent"]) == (
        "bo@example.com",
        "s9",
        "sync",
    )


async def test_a_move_from_no_stored_row_writes_nothing(
    links: Store, heads: dict[str, DocumentRow]
) -> None:
    await item_links_write.record_move(SOURCE, A, B)
    assert links.calls == []


async def test_an_unwritten_moved_item_leaves_no_alias_behind(
    links: Store, heads: dict[str, DocumentRow]
) -> None:
    """The new item takes a pending record before its aliases, so while its fetch has
    not written it, the source's catch-up and its removal both find and retract them."""
    heads[A] = doc(A)
    await item_links_write.record_move(SOURCE, A, B)
    assert links.tables() == ["records", "aliases"]
    record = links.record(B)
    assert record is not None and (record["state"], record["source_name"]) == ("pending", "docs")
    mark = links.mark()
    await item_links_write.record_move(SOURCE, A, B)  # the next pass meets the move again
    assert links.since(mark) == []
    await item_links_write.retract_source(SOURCE)
    assert links.live_alias_reasons(B) == {}
    assert links.record(B)["state"] == "retracted"  # type: ignore[index]


async def test_a_moved_item_written_keeps_its_aliases_and_takes_a_current_record(
    links: Store, heads: dict[str, DocumentRow]
) -> None:
    heads[A] = doc(A)
    await item_links_write.record_move(SOURCE, A, B)
    await on_wave([stored(doc(B))])
    assert links.live_alias_reasons(B) == {A: "moved", B: "lookup_form"}
    assert links.record(B)["state"] == "current"  # type: ignore[index]


async def test_a_move_before_the_gate_writes_nothing(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(item_links_write, "links_open", closed)
    await item_links_write.record_move(SOURCE, "https://x.example.com/a", "https://x.example.com/b")
    assert links.calls == []


async def test_unreadable_profile_defers_and_writes_nothing(links: Store) -> None:
    links.registered[(NS, "docs")] = SOURCE.source_id
    links.profiles = [
        {
            "namespace": NS,
            "source_name": "docs",
            "source_id": SOURCE.source_id,
            "kind": "profile",
            "rule_id": "p_profile",
            "value": "[]",
            "version": 1,
        }
    ]
    await on_wave([stored(_issue(fixed_by=CHANGE))])
    assert links.live(ISSUE) == {} and links.live_alias_reasons(ISSUE) == {}
    record = links.record(ISSUE)
    assert record is not None and record["state"] == "pending"
    with pytest.raises(profiles.ProfileUnreadable):
        await source_profile.read(SOURCE)


def test_move_writes_alias_before_fetch(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sync names the move to the link writer before the moved file is fetched."""
    old = _stored(world, "doc1", DOCS, "text")
    moved = _file("doc1", DOCS, REV1, webViewLink="https://docs.example.com/document/d/doc1/v2")
    world.files = [moved]
    seen: list[tuple[str, str, int]] = []

    async def record_move(src: KnowledgeSource, old_uri: str, new_uri: str) -> None:
        seen.append((old_uri, new_uri, len(world.upserts)))

    monkeypatch.setattr(item_links_write, "record_move", record_move)
    asyncio.run(source_sync.run_sync(full=True))
    new = source_sync.source_uri_of(moved)
    assert seen == [(old, new, 0)] and new in world.docs


def test_a_failed_move_fails_the_turn_with_nothing_fetched(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _stored(world, "doc1", DOCS, "text")
    world.files = [
        _file("doc1", DOCS, REV1, webViewLink="https://docs.example.com/document/d/doc1/v2")
    ]

    async def down(*_: Any) -> None:
        raise ConnectionError("store unavailable")

    monkeypatch.setattr(item_links_write, "record_move", down)
    asyncio.run(source_sync.run_sync(full=True))
    assert world.upserts == [] and old in world.docs
