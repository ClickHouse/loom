"""What a derive owns as its contributors change from build to build: the extractor
class is owned only where its contributor is registered, a derive of a build without
it leaves the extractor links and records a later build wrote as they are, and each
build compares only the digest classes it derives. A defect these fail on: a build
that tombstones the links of a contributor it does not run, rewrites a record it
cannot bring current, or reads another build's record as behind on a class it does not
derive."""

from __future__ import annotations

import pytest

from server.knowledge.app import item_links_write
from server.knowledge.domain import source_profile as profiles
from tests.unit.test_item_links_write import Store, doc, stored
from tests.unit.test_item_links_write import links as links  # the fixture
from tests.unit.test_source_profile_extractors import TICKET, _profile, _store_profile

# The registry of a build that runs field rules and stated URLs, and no extractor.
_LINKS_ONLY = slice(0, 2)


def test_the_extractor_class_is_owned_only_with_its_contributor_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert item_links_write.owned_classes() == (
        "field:",
        "stated:",
        "extractor:",
        "block:",
        "field:links",
    )
    assert item_links_write.derive_classes() == ("links", "extractors", "facets", "blocks")
    monkeypatch.setattr(
        item_links_write, "_CONTRIBUTORS", item_links_write._CONTRIBUTORS[_LINKS_ONLY]
    )
    assert item_links_write.owned_classes() == ("field:", "stated:")
    assert item_links_write.derive_classes() == ("links",)


async def test_a_derive_without_extractors_writes_nothing_over_their_links(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = "https://tracker.example.com/acme/41"
    row = doc(owner, content="Blocked by ENG-12, see https://code.example.com/acme/app/9")
    _store_profile(links, _profile(extractors=[TICKET]))
    await item_links_write.on_wave([stored(row)])
    live = set(links.live(owner))
    assert {asserter for asserter, _, _ in live} == {"extractor:docs/ticket_refs@1", "stated:text"}
    record = links.record(owner)
    assert record is not None
    # with the `text` part every derive stamps, whatever the served-text gate reads
    parts = set(profiles.digest_parts(record["profile_digest"]))
    assert parts == {"extractors", "links", profiles.TEXT_CLASS}
    mark = links.mark()
    monkeypatch.setattr(
        item_links_write, "_CONTRIBUTORS", item_links_write._CONTRIBUTORS[_LINKS_ONLY]
    )
    await item_links_write.on_wave([stored(row)])
    assert links.since(mark) == []
    assert set(links.live(owner)) == live
    assert links.record(owner) == record


def test_a_record_is_current_to_each_build_by_the_classes_it_derives() -> None:
    record = profiles.digest_text({"extractors": "b", "links": "a"})
    assert record == "extractors=b;links=a"
    # a build that derives `links` alone ignores the extractors part
    assert profiles.digest_current(record, {"links": "a"})
    assert profiles.digest_current(record, {"links": "a", "extractors": "b"})
    assert not profiles.digest_current(record, {"links": "a", "extractors": "c"})
    # a record without the part is behind once the profile runs an extractor, and
    # current while it runs none, whose class digests to ''
    assert not profiles.digest_current("links=a", {"links": "a", "extractors": "b"})
    assert profiles.digest_current("links=a", {"links": "a", "extractors": ""})
