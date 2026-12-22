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
from tests.unit.test_item_links_write import NS, ORG, Store, doc, stored
from tests.unit.test_item_links_write import links as links  # the fixture
from tests.unit.test_knowledge_source_sync import DOCS, REV1, _file, _stored, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

ISSUE = "https://tracker.example.com/acme/41"
CHANGE = "https://code.example.com/acme/app/changes/9"
SOURCE = KnowledgeSource(ORG, NS, "docs", "gdrive", "id-docs")
FIXED_BY = {"id": "fixed_by", "field": "fixed_by", "relation": "fixed_by"}


def _profile(store: Store, version: int = 1, **keys: Any) -> None:
    """The live profile rows of the `docs` source, replacing any before."""
    p = SourceProfile.model_validate(keys)
    store.profiles = [
        {
            "namespace": NS,
            "source_name": "docs",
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
    assert record["profile_digest"] == profiles.digest_text(wanted)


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


async def test_move_carries_older_moves(links: Store) -> None:
    a, b, c = (f"https://tracker.example.com/acme/{n}" for n in ("a", "b", "c"))
    await on_wave([stored(doc(a))])
    await item_links_write.record_move(SOURCE, a, b)
    assert links.live_alias_reasons(b) == {a: "moved"}
    await on_wave([stored(doc(b))])  # the derive keeps the moved alias
    assert links.live_alias_reasons(b) == {a: "moved", b: "lookup_form"}
    await item_links_write.record_move(SOURCE, b, c)
    assert links.live_alias_reasons(c) == {a: "moved", b: "moved"}
    moved = [r for r in links.newest_aliases().values() if r["owner_uri"] == c]
    assert {r["user_id"] for r in moved} == {"ada@example.com"}  # the item's identity
    assert {r["canonical_address"] for r in moved} == {c}


async def test_a_move_back_names_no_alias_to_itself(links: Store) -> None:
    a, b = "https://tracker.example.com/acme/a", "https://tracker.example.com/acme/b"
    await item_links_write.record_move(SOURCE, a, b)
    await item_links_write.record_move(SOURCE, b, a)
    assert links.live_alias_reasons(a) == {b: "moved"}


async def test_a_move_before_the_gate_writes_nothing(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(item_links_write, "links_open", closed)
    await item_links_write.record_move(SOURCE, "https://x.example.com/a", "https://x.example.com/b")
    assert links.calls == []


async def test_unreadable_profile_defers_and_writes_nothing(links: Store) -> None:
    links.profiles = [
        {
            "namespace": NS,
            "source_name": "docs",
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
