"""A head is compared by its stored text.

`MemoryRow.value` has two readings, by the statement that fed the row: the JSON type's
rendering for a row of the full projection (which carries the text beside it as
`value_text`), and the parsed text for a `SELECT *` row, a version row and a Postgres
head. The rendering drops a null member and an empty object member, serves a whole float
as an integer and nests a dotted key, so a comparison of one reading with the other
takes an unchanged head for a changed one. No ClickHouse.
"""

from __future__ import annotations

import json

import pytest

from server.memory.store import pg_memory, rows
from server.memory.store.delete_checks import checked_state_sha256
from server.memory.store.rows import MemoryRow
from tests.unit.test_version_row_value_bytes import _ch_row

# (the stored text, the JSON type's rendering of it)
_READINGS = [
    ('{"a": 1}', '{"a":1}'),
    ('{"a": 1.0}', '{"a":1}'),
    ('{"a": 1, "b": null}', '{"a":1}'),
    ('{"a": 1, "b": {}}', '{"a":1}'),
    ('{"a.b": 1}', '{"a":{"b":1}}'),
]


def _projected(text: str, rendered: str) -> MemoryRow:
    """The head as the full projection reads it: the rendering, the text beside it."""
    return rows._hydrate(_ch_row(value=rendered, value_text=text, value_json=rendered))


def _selected(text: str, **over: object) -> MemoryRow:
    """The head as a `SELECT *` reads it: the text alone."""
    return rows._hydrate(_ch_row(value=text, **over))


@pytest.mark.parametrize(("text", "rendered"), _READINGS)
def test_a_head_is_the_same_head_under_either_reading(text: str, rendered: str) -> None:
    """Fails when the compared value is the reading the statement gave: the projection's
    row then differs from its own version row and from the `SELECT *` row of one head,
    for every text but the first."""
    head = _projected(text, rendered)
    assert pg_memory.unchanged(head, rows.build_memory_version_row(head))
    assert rows.memory_head_state(head) == rows.memory_head_state(_selected(text))


@pytest.mark.parametrize(("text", "rendered"), _READINGS)
def test_the_checked_state_hash_is_one_hash_under_either_reading(text: str, rendered: str) -> None:
    """Fails when the hash a delete records from the projection's row is not the hash its
    recovery computes from the history's `SELECT *` row."""
    assert checked_state_sha256(_projected(text, rendered)) == checked_state_sha256(_selected(text))


def test_a_changed_text_or_version_is_a_changed_head() -> None:
    """Fails when the comparison takes two heads for one: another text, another version,
    or two texts that render alike."""
    head = _projected('{"a": 1, "b": null}', '{"a":1}')
    assert not pg_memory.unchanged(head, _selected('{"a": 2, "b": null}'))
    assert not pg_memory.unchanged(head, _selected('{"a": 1, "b": null}', version=101))
    assert not pg_memory.unchanged(head, _projected('{"a": 1}', '{"a":1}'))


def test_a_row_without_its_text_is_compared_by_its_value() -> None:
    """Fails when a row that carries no stored text (one built from a parsed value, a
    preview page's truncated row) is compared by anything but its `value`."""
    built = MemoryRow.from_snapshot({"value": {"b": None, "a": 1.0}})
    assert built.value_text == ""
    assert rows.compared_value(built) == '{"a":1.0,"b":null}'
    preview = rows._hydrate(_ch_row(value='{"a": 1', value_truncated=1))
    assert preview.value_text == ""
    assert rows.compared_value(preview) == json.dumps('{"a": 1')


def test_a_text_nested_past_the_parser_is_compared_as_its_text() -> None:
    """Fails when a stored text the parser refuses for its depth raises through the
    comparison."""
    deep = "[" * 100_000 + "]" * 100_000
    assert rows.compared_value(_projected(deep, '{"a":1}')) == json.dumps(deep)


def _nested(depth: int) -> str:
    """An object nested `depth` deep, as the comparison dumps it, whose innermost object
    holds two members."""
    return '{"a":' * (depth - 1) + '{"a":1,"b":2}' + "}" * (depth - 1)


def _parses(text: str) -> bool:
    try:
        rows.parse_memory_value(text)
    except RecursionError:
        return False
    return True


def _deepest_parsed() -> int:
    """The depth of the deepest `_nested` text the parser accepts, found by bisection."""
    accepted, refused = 1, 100_000
    assert _parses(_nested(accepted)) and not _parses(_nested(refused))
    while refused - accepted > 1:
        depth = (accepted + refused) // 2
        if _parses(_nested(depth)):
            accepted = depth
        else:
            refused = depth
    return accepted


def test_a_text_nested_to_the_parser_s_depth_is_compared_without_raising() -> None:
    """Fails when the dump of the parsed text is outside the handler: sorting the members
    of an object compares its keys one call deeper than the parser went, so the deepest
    text the parser accepts raises from the dump."""
    accepted = _deepest_parsed()
    for depth in range(accepted - 4, accepted + 5):
        text = _nested(depth)
        # The dump of the text's object is the text; past the depth, the text as a string.
        assert rows.compared_value(_projected(text, '{"a":1}')) in (text, json.dumps(text))
