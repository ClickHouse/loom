"""The mapping format: what `load` admits, and how an argument template is filled."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker.mapping import definition_digest, fill, load
from loom_source_worker.sync_types import ToolDefinition

_EXAMPLE = Path(__file__).parent / "fixtures" / "mapped" / "example" / "mapping.json"


def test_a_placeholder_with_no_value_drops_its_key() -> None:
    template = {
        "data": {
            "source": {"$value": "scope"},
            "start_cursor": {"$value": "cursor"},
            "sorts": [{"by": "edited"}, {"$value": "since"}],
            "page_size": 2,
        },
        "id": {"$value": "document_id"},
    }
    assert fill(template, {"scope": "space", "since": "2026-01-01T00:00:00Z"}) == {
        "data": {
            "source": "space",
            "sorts": [{"by": "edited"}, "2026-01-01T00:00:00Z"],
            "page_size": 2,
        }
    }
    assert fill(template, {}) == {"data": {"sorts": [{"by": "edited"}], "page_size": 2}}
    # The template itself is left as written.
    assert template["id"] == {"$value": "document_id"}


def test_a_tool_is_pinned_by_what_a_call_depends_on() -> None:
    tool = ToolDefinition("get", {"type": "object", "properties": {}}, None, True)
    same = ToolDefinition("get", {"properties": {}, "type": "object"}, None, True)
    assert definition_digest(tool) == definition_digest(same)
    for other in (
        ToolDefinition("got", tool.input_schema, None, True),
        ToolDefinition("get", {"type": "object"}, None, True),
        ToolDefinition("get", tool.input_schema, {"type": "object"}, True),
        ToolDefinition("get", tool.input_schema, None, False),
    ):
        assert definition_digest(other) != definition_digest(tool)


_DROP = object()


def _set(path: str, value: Any) -> Callable[[dict[str, Any]], None]:
    """A change to the example mapping: the key at a dotted path set, or dropped."""

    def apply(raw: dict[str, Any]) -> None:
        *parents, last = path.split(".")
        for key in parents:
            raw = raw[key]
        if value is _DROP:
            del raw[last]
        else:
            raw[last] = value

    return apply


_REFUSED: dict[str, Callable[[dict[str, Any]], None]] = {
    "a key the format does not name": _set("retries", 3),
    "a key the fetch does not name": _set("fetch.cache", True),
    "another version": _set("version", 2),
    "an origin that is not https": _set("link_origins", ["http://docs.example.test"]),
    "an origin with a path": _set("link_origins", ["https://docs.example.test/pages"]),
    "a text bound over the ceiling": _set("limits.max_text_bytes", 4_000_001),
    "a digest that is no sha256": _set("fetch.definition_sha256", "abc"),
    "a placeholder the format does not name": _set("fetch.arguments", {"id": {"$value": "user"}}),
    "a placeholder with a sibling key": _set(
        "fetch.arguments", {"id": {"$value": "document_id", "default": "x"}}
    ),
    "a fetch that names no document": _set("fetch.arguments", {"id": "fixed"}),
    "a fetch paged by a cursor": _set(
        "fetch.arguments", {"id": {"$value": "document_id"}, "after": {"$value": "cursor"}}
    ),
    "a listing that is text": _set("list.result", "text"),
    "a listing that names a document": _set(
        "list.arguments", {"data": {"id": {"$value": "document_id"}}}
    ),
    "a cursor path with no cursor placeholder": _set("list.arguments.data.start_cursor", _DROP),
    "a cursor path in a result that is the list": _set("list.items_path", []),
    "a time filter the listing does not declare": _set("list.changed_since", False),
    "a time filter with no modified time": _set("list.modified_path", _DROP),
    "an empty field path": _set("list.id_path", []),
    "a path into a text result": _set("fetch.id_path", ["id"]),
    "a structured fetch without its paths": _set("fetch.result", "structured"),
    "a title pattern with two groups": _set("fetch.title_regex", "<(h1|title)>(.*)<"),
    "a title pattern that does not compile": _set("fetch.title_regex", "<title>(.*"),
    "a link template without the id": _set("fetch.link_template", "https://docs.example.test/"),
    "a not-found check with no matcher": _set("removed", {"mode": "fetch_not_found"}),
    "a matcher on a mode that asks nothing": _set(
        "removed", {"mode": "none", "not_found": {"is_error": True, "text_prefix": "Not found:"}}
    ),
    "a denial that reads as not found": _set(
        "denied", {"is_error": True, "text_prefix": "Not found: no access"}
    ),
    "removal by a listing that is not complete": _set("list.complete", False),
}


@pytest.mark.parametrize("case", sorted(_REFUSED))
def test_load_refuses_a_mapping_outside_the_format(case: str) -> None:
    raw = json.loads(_EXAMPLE.read_text())
    if case == "removal by a listing that is not complete":
        raw["removed"] = {"mode": "listing"}
    load(json.dumps(raw).encode())
    _REFUSED[case](raw)
    with pytest.raises(ValueError):
        load(json.dumps(raw).encode())
