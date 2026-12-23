"""A page store's writes apply the namespace's keep-out: each block's creator is a
participant keyed by their user id, every write of a page goes through `native_write`, so
the incremental listing, the re-read of a page read too soon and the full listing each
store the page without a kept-out person's blocks and with everyone else's whole, and a
version that writes one of the person's forms at an address the entry erased is held.
Over the page store world of test_notion_source_sync."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.erasure.domain import keep_out
from server.knowledge.domain import discussion
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_native_keep_out import _entry, _keep_out
from tests.unit.test_notion_source_sync import (
    PAGE,
    _only_the_page,
    _page,
    _para,
    _run,
    _Store,
    _uri,
)
from tests.unit.test_notion_source_sync import world as world  # the fixture

ORG = "acme"
ANA, BO = "a0000001-aaaa-4aaa-8aaa-000000000001", "b0000002-bbbb-4bbb-8bbb-000000000002"


def _by(text: str, who: str) -> dict[str, Any]:
    user = {"object": "user", "id": who}
    return _para(text, id=f"{who[:8]}-{len(text):04d}", created_by=user, last_edited_by=user)


def _blocks(world: _Store) -> None:
    """The page: Ana's two paragraphs around one of Bo's."""
    _only_the_page(world)
    world.blocks[PAGE] = [
        _by("Ana plans the importer.", ANA),
        _by("Bo thinks the cache is stale.", BO),
        _by("Ana ships it on Friday.", ANA),
    ]


def _without_bo(world: _Store) -> None:
    content = world.docs[_uri(world, PAGE)]["input"].content
    assert "Ana plans the importer." in content and "Ana ships it on Friday." in content
    assert "Bo thinks" not in content


def test_every_block_creator_is_keyed_by_their_user_id(world: _Store) -> None:
    assert "notion" in discussion.UID_KINDS
    _blocks(world)
    _run()
    turn_map = world.docs[_uri(world, PAGE)]["turn_map"]
    assert [(p.store_id, p.store_kind) for p in turn_map.participants] == [
        # The page's creator first: the fixture's page names none.
        (ANA, "notion"),
        (BO, "notion"),
    ]
    assert {f"uid:notion:{ANA}", f"uid:notion:{BO}"} <= set(turn_map.speaker_keys())
    # No user id reaches the document's metadata or tags.
    doc = world.docs[_uri(world, PAGE)]
    assert ANA not in str(doc["metadata"]) and ANA not in str(doc["tags"])


@pytest.mark.parametrize("path", ["incremental", "unsettled", "full"])
def test_a_kept_out_block_creator_is_left_out_of_every_write(
    world: _Store, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    _blocks(world)
    if path == "unsettled":
        # Read 30 s after its revision: the next turn reads it again.
        world.now = datetime(2026, 1, 1, 0, 0, 30, tzinfo=UTC)
    _run()
    assert "Bo thinks" in world.docs[_uri(world, PAGE)]["input"].content
    # An entry holds the person's user id, as a person erasure of a page store writes it.
    _keep_out(monkeypatch, _entry(uids=(f"notion:{BO}",)))
    if path == "incremental":
        world.pages[PAGE] = _page(PAGE, "2026-03-01T00:10:00.000Z", title="Design notes")
        world.now = datetime(2026, 3, 1, 0, 20, tzinfo=UTC)
        _run()
    elif path == "unsettled":
        world.now = datetime(2026, 1, 1, 0, 1, tzinfo=UTC)
        _run()
    else:
        # The copy is lost: the full listing finds the page without one and reads it.
        world.docs.pop(_uri(world, PAGE))
        _run(full=True)
    assert world.upserts == 2
    _without_bo(world)
    turn_map = world.docs[_uri(world, PAGE)]["turn_map"]
    assert f"uid:notion:{BO}" not in turn_map.speaker_keys()


def test_a_version_writing_the_person_s_form_at_an_erased_address_is_held(
    world: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _only_the_page(world)
    world.blocks[PAGE] = [_by("Write to bo@example.com for access.", ANA)]
    forms = keep_out.form_sha256(ORG, keep_out.Identifiers(emails=["bo@example.com"]), [])
    _keep_out(monkeypatch, _entry(added=(_uri(world, PAGE),), forms=forms))
    _run()
    assert world.upserts == 0 and _uri(world, PAGE) not in world.docs
