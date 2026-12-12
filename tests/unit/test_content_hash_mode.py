"""The canonical content-hash mode switch (PR #2224).

`projection` keeps a new build's read tokens, verify preconditions and
attestations interchangeable with the previous build's while a fleet
upgrades; `complete` (flip after every node runs the new build) hashes the
value a read serves (`served_row_value`).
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
from server.memory.store.rows import parse_memory_value


@pytest.fixture(autouse=True)
def mode_projection(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_content_hash_mode", "projection")


def _old_build_served_hash(value: dict) -> str:
    """The hash the previous build (N-1) issued: sha256 over its native JSON
    rendering of the object (null/empty members omitted)."""
    return sha256_value(native_rendered_value(value))


def _row(value, value_json: str | None = None) -> dict:
    # The `value` column holds what SERVED_VALUE serves: the full stored text for an
    # object row (the '{' branch), the native rendering for a list row, the stored
    # text for a scalar (the len > 2 fallback).
    if isinstance(value, dict):
        served = json.dumps(value)
    elif isinstance(value, list):
        served = json.dumps(native_rendered_value(value), separators=(",", ":"))
    else:
        served = str(value)
    return {
        "value": served,
        "value_json": value_json
        if value_json is not None
        else json.dumps(native_rendered_value(value), separators=(",", ":")),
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


def test_complete_mode_hashes_the_value_a_read_serves():
    # `complete` hashes what the row serves (`served_row_value`): the JSON column's
    # object with its strings as the stored text spells them. A null or empty member
    # has no leaf in the column, so it is not part of the served value or the token.
    value = {"title": "hello", "note": None, "tags": [], "meta": {}}
    row = _row(value)
    from server.settings import settings

    settings.memory_content_hash_mode = "complete"
    assert served_row_value(row) == {"title": "hello", "tags": []}
    assert row_content_hash(row) == served_content_sha256(served_row_value(row))
    assert row_content_hash(row) != served_content_sha256(value)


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
    assert (
        live_sha256("", text)
        == served_content_sha256(json.loads(text))
        == sha256_value(json.loads(text))
    )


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


def test_projection_trivial_object_agrees_with_row_hash_and_old_build():
    # A value whose native rendering is "{}" (all members null/empty): the previous
    # build's SERVED_VALUE fell back to the stored text, so its canonical hash is the
    # FULL value — and every projection-mode surface must compute the same one.
    value = {"a": None}
    row = _row(value, value_json="{}")
    full = served_content_sha256(value)
    assert served_content_sha256(native_rendered_value(value)) != full
    assert row_content_hash(row) == full
    assert content_sha256_of(value) == full
    assert live_sha256("", json.dumps(value)) == full
    # the old build's token for the same row: it served the stored text
    assert content_sha256_of(value) == served_content_sha256(
        served_row_value({"value": json.dumps(value), "value_json": "{}"})
    )


def test_projection_helpers_agree_for_rendered_and_trivial_objects():
    # Every projection-mode surface — the read token (content_sha256_of over the served
    # value), verify's precondition (row_content_hash) and live recomputation — computes
    # the same canonical hash for the same unchanged row, for rendered and trivial
    # objects alike (Bugbot: "Projection hash helpers disagree").
    cases = [
        {"keep": 1, "omitted": None, "nested": {}},
        {"a": None},
        {"all": None, "both": []},
        {"keep": 1},
        [1, None, {"a": None}],
        "plain",
    ]
    for value in cases:
        row = _row(value)
        served = parse_memory_value(row["value"])
        assert (
            content_sha256_of(served) == row_content_hash(row) == live_sha256("", json.dumps(value))
        )
    # complete mode: every surface agrees on the hash of the value the row serves
    # (the served object, not the raw written one). content_sha256_of hashes what it is
    # given, so it binds the row's token over the served value.
    from server.settings import settings

    settings.memory_content_hash_mode = "complete"
    for value in cases:
        row = _row(value)
        persisted = served_row_value(row)
        assert row_content_hash(row) == served_content_sha256(persisted)
        assert content_sha256_of(persisted) == served_content_sha256(persisted)


def test_projection_dotted_key_hashes_clickhouse_rendering_not_literal():
    # ClickHouse renders {"a.b":1} in the JSON column as {"a":{"b":1}}; the read token
    # must hash that rendering (the text the previous build served), never the literal
    # dotted key the stored text holds.
    row = _row({"a.b": 1}, value_json='{"a":{"b":1}}')
    rendering = served_content_sha256({"a": {"b": 1}})
    assert row_content_hash(row) == rendering
    assert row_content_hash(row) != served_content_sha256({"a.b": 1})
    assert row_content_hash(row) != served_content_sha256(json.loads(row["value"]))


def test_projection_dotted_key_token_surfaces_agree():
    # The surfaces that must issue the same token for one row: the read (_served_hashes),
    # a proposal's approval (_refusal), verify and the promotion refusal all hash the
    # row's value_json projection; hashing the rendering's own decoded text agrees
    # with it.
    row = _row({"a.b": 1}, value_json='{"a":{"b":1}}')
    token = row_content_hash(row)
    assert token == content_sha256_of(json.loads('{"a":{"b":1}}'))
    assert token == served_content_sha256({"a": {"b": 1}})


@pytest.mark.parametrize(
    "raw, rendered, expected",
    [
        ({"a.b": 1}, '{"a":{"b":1}}', {"a": {"b": 1}}),
        ({"x": {"a.b": 1, "z": None}}, '{"x":{"a":{"b":1}}}', {"x": {"a": {"b": 1}}}),
        # ClickHouse normalizes numbers and expands escapes in the JSON column.
        ({"a": 1.0}, '{"a":1}', {"a": 1}),
        ({"a": 1e2}, '{"a":100}', {"a": 100}),
        ({"a": "\\u0041"}, '{"a":"A"}', {"a": "A"}),
    ],
)
def test_projection_row_hash_follows_the_json_column_rendering(raw, rendered, expected):
    row = _row(raw, value_json=rendered)
    assert row_content_hash(row) == served_content_sha256(expected)
    # The modeled decoded hash can only reproduce the member dropping, so a rendering
    # ClickHouse normalizes beyond that (dotted keys, numbers) diverges from it; the
    # row's own value_json is the authoritative text.
    assert content_sha256_of(json.loads(json.dumps(raw))) != served_content_sha256(expected)


def test_projection_dotted_trivial_rendering_falls_back_to_full_text():
    # {"a.b": null} renders to {} (length 2): the previous build served the full stored
    # text, so the canonical hash is the FULL value, dotted key and null included.
    row = _row({"a.b": None}, value_json="{}")
    assert row_content_hash(row) == served_content_sha256({"a.b": None})


def test_complete_mode_dotted_key_hashes_the_served_rendering():
    # ClickHouse nests a dotted key in the JSON column, and a read serves the nested
    # object (the leaves of the text's flat key name one path), so `complete` hashes
    # that rendering, never the literal dotted key of the stored text.
    row = _row({"a.b": 1}, value_json='{"a":{"b":1}}')
    from server.settings import settings

    settings.memory_content_hash_mode = "complete"
    assert row_content_hash(row) == served_content_sha256({"a": {"b": 1}})
    assert row_content_hash(row) != served_content_sha256({"a.b": 1})
