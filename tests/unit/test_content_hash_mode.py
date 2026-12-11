"""The canonical content-hash mode switch (PR #2224).

`projection` keeps a new build's read tokens, verify preconditions and
attestations interchangeable with the previous build's while a fleet
upgrades; `complete` (flip after every node runs the new build) hashes the
full persisted value.
"""

import json

import pytest

from server.core.hashing import (
    native_rendered_value,
    served_content_sha256,
    served_row_value,
    sha256_value,
)
from server.memory.domain.trust import (
    content_sha256_of,
    live_sha256,
    row_content_hash,
    row_content_sha256,
)


@pytest.fixture(autouse=True)
def mode_projection(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_content_hash_mode", "projection")


def _old_build_served_hash(value: dict) -> str:
    """The hash the previous build (N-1) issued: sha256 over its native JSON
    rendering of the object (null/empty members omitted)."""
    return sha256_value(native_rendered_value(value))


def _row(value: dict, value_json: str | None = None) -> dict:
    return {
        "value": json.dumps(value),
        "value_json": value_json if value_json is not None else json.dumps(
            native_rendered_value(value), separators=(",", ":")
        ),
    }


def test_projection_row_token_matches_old_build_token():
    value = {"title": "hello", "note": None, "tags": [], "meta": {}}
    row = _row(value)
    # A new-build read token equals the hash the old build served for the same object.
    assert row_content_hash(row) == _old_build_served_hash(value)
    # And an old build's verify (over its own served rendering) accepts it: both
    # compute the same Hp. S1 (old-read token -> new verify) passes.
    assert row_content_hash(row) == served_content_sha256(
        served_row_value({"value": json.dumps(native_rendered_value(value)), "value_json": "{}"})
    )


def test_projection_value_json_authoritative_over_stored_text():
    # The stored text is full, the value_json column is the old native rendering.
    value = {"keep": 1, "omitted": None, "empty": {}}
    row = {"value": json.dumps(value), "value_json": '{"keep":1}'}
    assert row_content_hash(row) == served_content_sha256({"keep": 1})
    assert row_content_hash(row) != served_content_sha256(value)


def test_scalar_row_hashes_raw_text_in_both_modes():
    # Old builds served scalar rows as their raw text (value_json "{}"); the
    # len > 2 rule reproduces that text fallback.
    row = {"value": json.dumps("plain text"), "value_json": "{}"}
    assert row_content_hash(row) == served_content_sha256("plain text")


def test_complete_mode_hashes_full_value():
    value = {"title": "hello", "note": None, "tags": [], "meta": {}}
    row = _row(value)
    from server.settings import settings

    settings.memory_content_hash_mode = "complete"
    assert row_content_hash(row) == served_content_sha256(value)
    assert row_content_hash(row) != _old_build_served_hash(value)


@pytest.mark.parametrize(
    "value, expected",
    [
        ({"keep": 1, "omit": None}, {"keep": 1}),
        ({"keep": 1, "empty": {}}, {"keep": 1}),
        ({"a": {"b": None, "c": {}}, "d": 0}, {"a": {}, "d": 0}),
        ({"z": "", "f": False, "l": [1, None]}, {"z": "", "f": False, "l": [1, None]}),
        ([1, None, {"a": None}], [1, None, {}]),
        ("plain", "plain"),
        (0, 0),
    ],
)
def test_native_rendered_value_projection_rule(value, expected):
    assert native_rendered_value(value) == expected


def test_content_sha256_of_follows_mode():
    value = {"title": "hello", "note": None}
    assert content_sha256_of(value) == served_content_sha256({"title": "hello"})
    from server.settings import settings

    settings.memory_content_hash_mode = "complete"
    assert content_sha256_of(value) == served_content_sha256(value)


def test_live_sha256_projection_hashes_old_rendering_of_text():
    text = '{"title":"hello","note":null}'
    assert live_sha256("", text) == served_content_sha256({"title": "hello"})
    # a stored column always wins
    assert live_sha256("0" * 64, text) == "0" * 64


def test_live_sha256_complete_hashes_text():
    text = '{"title":"hello","note":null}'
    from server.settings import settings

    settings.memory_content_hash_mode = "complete"
    assert live_sha256("", text) == served_content_sha256(
        json.loads(text)
    ) == sha256_value(json.loads(text))


def test_row_content_hash_memoryrow_attribute_path():
    # A MemoryRow carries value_json as an attribute; _row_field uses it.
    from server.memory.store.rows import MemoryRow

    value = {"title": "hello", "note": None}
    row = MemoryRow(
        memory_id="m1",
        org="org",
        namespace="ns",
        agent="",
        user_id="",
        session_id="",
        memory_key="k",
        memory_type="plain",
        value=value,
        confidence=0.0,
        version=1,
        pinned=False,
        created_at=__import__("datetime").datetime(2026, 1, 1),
        expires_at=None,
        value_json=json.dumps({"title": "hello"}, separators=(",", ":")),
    )
    assert row_content_hash(row) == served_content_sha256({"title": "hello"})


def test_row_content_sha256_unset_column_hashes_projection():
    import datetime

    from server.memory.store.rows import MemoryRow

    value = {"title": "hello", "note": None}
    row = MemoryRow(
        memory_id="m1",
        org="org",
        namespace="ns",
        agent="",
        user_id="",
        session_id="",
        memory_key="k",
        memory_type="plain",
        value=value,
        confidence=0.0,
        version=1,
        pinned=False,
        created_at=datetime.datetime(2026, 1, 1),
        expires_at=None,
        content_sha256="",
        value_json=json.dumps({"title": "hello"}, separators=(",", ":")),
    )
    assert row_content_sha256(row) == served_content_sha256({"title": "hello"})
