"""A page's own tags reach its copy: written through `native_write`, the copy carries the
base tags, its `state:` and `prop-` tags and the managed `created:` tag, leads its text with
its rich-text properties, and its metadata says where and how it was read. Over the page
store world of test_notion_source_sync."""

from __future__ import annotations

from typing import Any

from server.core.hashing import sha256_text
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_notion_source_sync import (
    DB,
    PAGE,
    ROW1,
    _only_the_page,
    _page,
    _rt,
    _run,
    _source,
    _Store,
    _uri,
)
from tests.unit.test_notion_source_sync import world as world  # the fixture


def _prop(kind: str, value: Any) -> dict[str, Any]:
    return {"id": kind[:2], "type": kind, kind: value}


PROPERTIES = {
    "Name": _prop("title", _rt("Design notes")),
    "Status": _prop("status", {"name": "In review"}),
    "Labels": _prop("multi_select", [{"name": "API"}, {"name": "Search"}]),
    "Team": _prop("select", {"name": "Platform"}),
    "Context": _prop("rich_text", _rt("Replaces the old importer.")),
    "Owner": _prop("people", [{"object": "user", "id": "u1"}]),
}


def test_a_page_s_status_and_options_are_tags_of_its_copy(world: _Store) -> None:
    _only_the_page(world)
    world.pages[PAGE] |= {"created_time": "2025-11-02T08:00:00.000Z", "properties": PROPERTIES}
    _run()
    doc = world.docs[_uri(world, PAGE)]
    assert doc["tags"] == [
        "source-kind:design_doc",
        "source:wiki",
        "state:in-review",
        "prop-labels:api",
        "prop-labels:search",
        "prop-team:platform",
        "created:2025-11",
        "repo:abc",
    ]
    content = "Context: Replaces the old importer.\n\nText of 1111."
    assert doc["input"].content == content
    assert doc["metadata"] == {
        "source_kind": "notion",
        "source_name": "wiki",
        "source_revision": "2026-01-01T00:00:00.000Z",
        "ingested_from": PAGE,
        "ingested_format": "blocks",
        "source_created_at": "2025-11-02T08:00:00+00:00",
        "source_item_type": "other_document",
        "source_status": "current",
        "read_at": "2026-03-01T00:00:00.000Z",
        "text_sha256": sha256_text(f"Design notes\n{content}\n{{}}"),
    }


def test_a_database_row_s_properties_come_from_the_query_that_listed_it(world: _Store) -> None:
    world.sources[0] = _source(config={"page_ids": [], "database_ids": [DB]})
    world.rows = [ROW1]
    world.pages[ROW1] = _page(ROW1, "2026-01-02T00:00:00.000Z", parent=DB) | {
        "properties": PROPERTIES
    }
    _run()
    doc = world.docs[_uri(world, ROW1)]
    assert [t for t in doc["tags"] if t.startswith(("state:", "prop-"))] == [
        "state:in-review",
        "prop-labels:api",
        "prop-labels:search",
        "prop-team:platform",
    ]
    assert doc["input"].content.startswith("Context: Replaces the old importer.\n\n")
    # The query's row is the page object: no page read was needed for its properties.
    assert not [r for r in world.requests if r.url.path == f"/v1/pages/{ROW1}"]


def test_an_edit_of_a_property_alone_rewrites_the_tags(world: _Store) -> None:
    _only_the_page(world)
    world.pages[PAGE] |= {"properties": PROPERTIES}
    _run()
    edited = {**PROPERTIES, "Status": _prop("status", {"name": "Done"})}
    world.pages[PAGE] |= {"last_edited_time": "2026-02-01T00:00:00.000Z", "properties": edited}
    _run()
    tags = world.docs[_uri(world, PAGE)]["tags"]
    assert "state:done" in tags and "state:in-review" not in tags
