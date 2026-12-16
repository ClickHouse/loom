"""The canonical content-hash mode switch (PR #2224).

`projection` keeps a new build's read tokens, verify preconditions and
attestations interchangeable with the previous build's while a fleet
upgrades; `complete` (flip after every node runs the new build) hashes the
value a read serves (its `SERVED_VALUE` text parsed, the object a point read hashes).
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
    canonical_content_sha256,
    content_sha256_of,
    live_sha256,
    row_content_hash,
    row_content_sha256,
    same_content_as_stored,
    selected_row_sha256,
    served_value_sha256,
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
    # object row (the '{' branch) and for a top-level array or scalar (the len > 2
    # fallback, which serves the stored text verbatim). The `value_json` column holds
    # the JSON column's rendering for an object; a non-object value is not serialized
    # into it, so the column is "{}".
    if isinstance(value, dict):
        served = json.dumps(value)
    elif isinstance(value, list):
        served = json.dumps(value)
    else:
        served = str(value)
    return {
        "value": served,
        "value_json": value_json
        if value_json is not None
        else (
            "{}"
            if not isinstance(value, dict)
            else json.dumps(native_rendered_value(value), separators=(",", ":"))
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


@pytest.mark.parametrize("mode", ["projection", "complete"])
@pytest.mark.parametrize("bits", [[True, 2], [False, 2], [True, 2.5], [True, False]])
def test_boolean_array_write_token_matches_the_column_projection(monkeypatch, mode, bits):
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_content_hash_mode", mode)
    value = {"bits": bits}
    mixed = any(type(item) in (int, float) for item in bits)
    projected = {"bits": [int(item) if isinstance(item, bool) and mixed else item for item in bits]}
    assert canonical_content_sha256(value) == sha256_value(
        projected if mode == "projection" else value
    )


def test_history_uses_the_actual_projection_for_a_mixed_boolean_array():
    from server.memory.app.curation import _served_sha256
    from server.memory.store.history import HistoryVersion

    row = HistoryVersion.from_row(
        {
            "value": '{"bits":[true,2]}',
            "value_json": '{"bits":[1,2]}',
            "projected_value": '{"bits":[1,2]}',
        }
    )
    assert _served_sha256(row) == sha256_value({"bits": [1, 2]})


@pytest.mark.parametrize("mode", ["projection", "complete"])
@pytest.mark.parametrize(
    ("bits", "projected"),
    [
        ([True, 2, "x"], [True, 2, "x"]),
        ([True, 2, None], [1, 2, None]),
        ([[True], [2]], [[1], [2]]),
        ([True, {"a": 2}], [True, {"a": 2}]),
    ],
)
def test_boolean_array_conversion_follows_the_common_column_type(
    monkeypatch, mode, bits, projected
):
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_content_hash_mode", mode)
    assert canonical_content_sha256({"bits": bits}) == sha256_value(
        {"bits": projected if mode == "projection" else bits}
    )


def test_projection_value_json_authoritative_over_stored_text():
    # The stored text is full, the value_json column is the old native rendering.
    value = {"keep": 1, "omitted": None, "empty": {}}
    row = {"value": json.dumps(value), "value_json": '{"keep":1}'}
    assert row_content_hash(row) == served_content_sha256({"keep": 1})
    assert row_content_hash(row) != served_content_sha256(value)


def test_nullable_number_array_has_the_legacy_hash_before_and_after_insert():
    value = {"items": [1.5, None, 9007199254740993]}
    projected = {"items": [1.5, None, 9007199254740992]}
    row = _row(value)
    row["projected_value"] = json.dumps(projected)
    assert canonical_content_sha256(value) == row_content_hash(row) == sha256_value(projected)
    assert not same_content_as_stored(value, sha256_value(projected))


def test_scalar_row_hashes_raw_text_in_both_modes():
    # Old builds served scalar rows as their raw text (value_json "{}"); the
    # len > 2 rule reproduces that text fallback.
    row = {"value": json.dumps("plain text"), "value_json": "{}"}
    assert row_content_hash(row) == served_content_sha256("plain text")


def test_complete_mode_hashes_the_value_a_read_serves():
    # `complete` hashes what the row serves: its `SERVED_VALUE` text parsed, with the
    # null and empty members, whole floats and as-written strings of the stored text
    # preserved — the object a point read hashes (`MemoryRow.value`), so a listing
    # token and a point-read token agree for the same revision. The JSON column's
    # rendering (which drops those members) is not the served value or the token.
    value = {"title": "hello", "note": None, "tags": [], "meta": {}}
    row = _row(value)
    from server.settings import settings

    settings.memory_content_hash_mode = "complete"
    assert row_content_hash(row) == served_content_sha256(json.loads(row["value"]))
    assert row_content_hash(row) == served_content_sha256(value)
    assert row_content_hash(row) != served_content_sha256({"title": "hello", "tags": []})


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
    # A MemoryRow carries value_json as an attribute; row_content_hash reads the value
    # the row was hydrated with, the same served text a listing parses.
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
    # objects alike (the projection helpers disagreed before this change).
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
    # (its SERVED_VALUE text parsed, not the raw written one for a non-object row).
    # content_sha256_of hashes what it is given, so it binds the row's token over the
    # served value.
    from server.settings import settings

    settings.memory_content_hash_mode = "complete"
    for value in cases:
        row = _row(value)
        served = parse_memory_value(row["value"])
        assert row_content_hash(row) == served_content_sha256(served)
        assert content_sha256_of(served) == served_content_sha256(served)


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
    # The modeled cast reproduces the column's rendering for the same text — a dotted
    # key nests, a whole float and a big integer render as integers, an escape
    # expands — so the decoded-value hash (a fresh write's token) equals the row's
    # own value_json token: the two never diverge for these renderings.
    assert content_sha256_of(json.loads(json.dumps(raw))) == served_content_sha256(expected)


def test_projection_dotted_trivial_rendering_falls_back_to_full_text():
    # {"a.b": null} renders to {} (length 2): the previous build served the full stored
    # text, so the canonical hash is the FULL value, dotted key and null included.
    row = _row({"a.b": None}, value_json="{}")
    assert row_content_hash(row) == served_content_sha256({"a.b": None})


@pytest.mark.parametrize(
    "value, expected",
    [
        ({"a.c": 2, "a": {"b": 1}}, {"a": {"b": 1, "c": 2}}),
        ({"a": {"b": 1}, "a.c": 2}, {"a": {"b": 1, "c": 2}}),
        ({"a.b.c": 1, "a.b": {"d": 2}}, {"a": {"b": {"c": 1, "d": 2}}}),
        ({"a.b": {"d": 2}, "a.b.c": 1}, {"a": {"b": {"c": 1, "d": 2}}}),
    ],
)
def test_projection_dotted_and_nested_keys_of_one_prefix_keep_both_members(value, expected):
    # ClickHouse casts both key orders of {"a.c":2,"a":{"b":1}} to
    # {"a":{"b":1,"c":2}} (the dotted path merges into the nested object, recursively
    # for longer paths), so the previous build's token is the merged object's hash:
    # the projection must keep both members, never drop the dotted one for the
    # object's nor the object's for the dotted one's.
    row = _row(value)
    assert row_content_hash(row) == served_content_sha256(expected)
    # The fresh-write token (content_sha256_of) is the same rendering, so the two
    # never diverge for these objects either.
    assert content_sha256_of(json.loads(json.dumps(value))) == served_content_sha256(expected)


@pytest.mark.parametrize(
    "value, expected",
    [
        # The object the cast renders last is the one a parse keeps: the nested or
        # dotted object wins over a scalar at the same path, in either key order.
        ({"a.b": 1, "a": 2}, {"a": {"b": 1}}),
        ({"a": 2, "a.b": 1}, {"a": {"b": 1}}),
        ({"a.b.c": 1, "a.b": 2}, {"a": {"b": {"c": 1}}}),
        ({"a.b": 2, "a.b.c": 1}, {"a": {"b": {"c": 1}}}),
    ],
)
def test_projection_object_at_a_path_wins_over_a_scalar(value, expected):
    row = _row(value)
    assert row_content_hash(row) == served_content_sha256(expected)


def test_projection_a_repeated_key_without_a_shared_path_falls_back_to_the_rendering():
    # ClickHouse casts a repeated top-level key whose occurrences share no path (a
    # scalar beside a subobject with distinct leaves) verbatim, so the model refuses it
    # (an app writer cannot emit one: dict values serialize without duplicates) and
    # serves the value_json rendering instead. With no usable rendering the fallback
    # serves the text's parse, which `json.loads` keeps last: the same object the new
    # build's read serves for the verbatim text. For the order whose last occurrence is
    # the object, that parse is the cast's too, so the fresh-write rendering binds the
    # previous build's token: 6377e7d1 = sha256_value({"a":{"b":2}}).
    for text in ('{"a":1,"a":{"b":2}}', '{"a":{"b":2},"a":1}'):
        row = {"value": text, "value_json": "{}"}
        assert row_content_hash(row) == served_content_sha256(json.loads(text))
    row = {
        "value": '{"a":1,"a":{"b":2}}',
        "value_json": json.dumps(json.loads('{"a":1,"a":{"b":2}}')),
    }
    assert row_content_hash(row) == served_content_sha256({"a": {"b": 2}})


@pytest.mark.parametrize(
    "value, expected",
    [
        # A whole float renders as the integer the JSON column reads it back as: the
        # double's shortest digits in fixed form, so 2**64 reads back
        # 18446744073709552000, never the exact 2**64 int() would give, and
        # 9.999999999999999e20 reads back 999999999999999900000.
        ({"n": 1.8446744073709552e19}, {"n": 18446744073709552000}),
        ({"n": 9.999999999999999e20}, {"n": 999999999999999900000}),
        # From 1e21 the column renders scientific, which reads back as the float
        # itself, not an integer.
        ({"n": 1e21}, {"n": 1e21}),
        ({"n": 1e30}, {"n": 1e30}),
        # An integer directly beside a float in one array unifies with it as a double
        # and reads back rounded (9007199254740993 -> 9007199254740992); the same for
        # arrays of arrays, but never an integer in a nested array beside a float
        # outside it, nor beside an object member.
        ({"a": [9007199254740993, 0.5]}, {"a": [9007199254740992, 0.5]}),
        ({"a": [0.5, 9007199254740993]}, {"a": [0.5, 9007199254740992]}),
        ({"a": [[9007199254740993], [0.5]]}, {"a": [[9007199254740992], [0.5]]}),
        ({"a": [9007199254740993, [0.5]]}, {"a": [9007199254740993, [0.5]]}),
        ({"a": [9007199254740993, {"b": 0.5}]}, {"a": [9007199254740993, {"b": 0.5}]}),
    ],
)
def test_projection_whole_floats_and_array_integers_read_back_as_the_column_renders(
    value, expected
):
    row = _row(value)
    assert row_content_hash(row) == served_content_sha256(expected)
    assert content_sha256_of(json.loads(json.dumps(value))) == served_content_sha256(expected)


def test_projection_postgres_head_hashes_the_full_served_value(monkeypatch):
    # Postgres keeps the stored text in both columns (there is no JSON column
    # rendering to serve), so the previous build's Postgres token hashed the full
    # value, and every projection-mode surface — listing, point read, verify, a
    # proposal and the promotion refusal — binds that same full token, never the
    # rendering a ClickHouse row serves (which differs per store, as it did before).
    from server.settings import settings

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    pg = {"value": '{"a": 1, "b": null}', "value_json": '{"a": 1, "b": null}'}
    full = served_content_sha256({"a": 1, "b": None})
    assert served_value_sha256(pg) == full
    assert row_content_hash(pg) == full
    ch = {"value": '{"a": 1, "b": null}', "value_json": '{"a":1}'}
    assert row_content_hash(ch) == served_content_sha256({"a": 1})
    assert served_value_sha256(pg) != row_content_hash(ch)
    assert row_content_hash(pg) != row_content_hash(ch)


def test_projection_postgres_row_hashes_the_full_value_on_every_surface(monkeypatch):
    # A Postgres head binds the full served value wherever a row reaches a hash: the
    # listing and point-read token, verify's precondition and a selected row's live
    # recomputation when its column is unset; the stored column, when set, is the
    # write's own full-value hash and wins.
    from server.settings import settings

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    pg = {"value": '{"a": 1, "b": null}', "value_json": '{"a": 1, "b": null}'}
    full = served_content_sha256({"a": 1, "b": None})
    assert row_content_hash(pg) == served_value_sha256(pg) == full
    assert selected_row_sha256(pg) == full
    assert selected_row_sha256({**pg, "content_sha256": full}) == full


def test_projection_array_row_hashes_the_full_value_and_converges_with_its_write():
    # A top-level array is served as its stored text verbatim (a non-object value is
    # not serialized into the JSON column, which holds "{}"), so its projection token
    # is the full value — the previous build's raw-text token for such rows. A fresh
    # write's hash (content_sha256_of) records under the same token, so the two never
    # diverge (the committed row used to hash the float-coerced rendering
    # instead, changing the token across builds). A committed row whose stored text already normalized the float keeps
    # its own full-value token, and the surfaces agree with it.
    row = _row([1.0])
    token = sha256_value([1.0])
    assert row_content_hash(row) == token
    assert content_sha256_of([1.0]) == token
    assert live_sha256("", row["value"]) == token
    assert row_content_hash(row) != sha256_value([1])
    committed = {"value": "[1]", "value_json": "{}"}
    assert row_content_hash(committed) == sha256_value([1])
    assert content_sha256_of([1]) == sha256_value([1])
    assert live_sha256("", "[1]") == sha256_value([1])


def test_complete_mode_dotted_key_hashes_the_served_object():
    # `SERVED_VALUE` serves the stored text of a valid JSON object, so `complete`
    # hashes the dotted key as the text holds it — the object a point read hashes —
    # never the JSON column's nested rendering (which `projection` keeps instead).
    row = _row({"a.b": 1}, value_json='{"a":{"b":1}}')
    from server.settings import settings

    settings.memory_content_hash_mode = "complete"
    assert row_content_hash(row) == served_content_sha256({"a.b": 1})
    assert row_content_hash(row) != served_content_sha256({"a": {"b": 1}})


def test_complete_mode_listing_and_point_read_tokens_agree():
    # A listing token (a raw mapping) and a point-read token (a
    # MemoryRow) must hash the same complete-mode value for one revision — a
    # whole-number float and a null member included, which the JSON column renders
    # away (1.0 -> 1, null dropped) but the served text keeps.
    from datetime import datetime

    from server.memory.store.rows import MemoryRow
    from server.settings import settings

    settings.memory_content_hash_mode = "complete"
    raw = {"count": 1.0, "none": None, "keep": "x"}
    served_text = json.dumps(raw)
    rendered = '{"count":1,"keep":"x"}'
    # ClickHouse-style listing row: value is SERVED_VALUE's output (the stored text),
    # value_json is the JSON column's rendering.
    ch_listed = row_content_hash({"value": served_text, "value_json": rendered})
    # Postgres-style listing row: the authority's head keeps the stored text in both.
    pg_listed = row_content_hash({"value": served_text, "value_json": served_text})
    point = row_content_hash(
        MemoryRow(
            memory_id="m1",
            org="org",
            namespace="ns",
            agent="",
            user_id="",
            session_id="",
            memory_key="k",
            memory_type="plain",
            value=raw,
            confidence=0.0,
            version=1,
            pinned=False,
            created_at=datetime(2026, 1, 1),
            expires_at=None,
            value_json=rendered,
        )
    )
    assert ch_listed == point == served_content_sha256(raw)
    assert pg_listed == point
    # A text with a repeated key is not valid JSON to ClickHouse's isValidJSON, so
    # SERVED_VALUE serves the column rendering; the mirror must too.
    assert row_content_hash({"value": '{"a": 1, "a": 2}', "value_json": '{"a":2}'}) == (
        served_content_sha256({"a": 2})
    )
    # projection keeps the previous build's token: the column rendering, not the text.
    settings.memory_content_hash_mode = "projection"
    assert row_content_hash(
        {"value": served_text, "value_json": rendered}
    ) == served_content_sha256({"count": 1, "keep": "x"})


def test_canonical_content_sha256_records_the_committed_rows_token():
    # A fresh write records `canonical_content_sha256(value)`, and the committed row
    # binds that same token on every surface (the read token, verify's precondition,
    # live recomputation), so a write and its row never diverge in projection mode.
    # The value renders unchanged (no null/empty member, no float), so the recorded
    # token is the served rendering's hash — the previous build's token too.
    value = {"meta": {"flag": True}, "score": 1, "term": "Example"}
    row = _row(value)
    assert canonical_content_sha256(value) == content_sha256_of(value)
    assert canonical_content_sha256(value) == row_content_hash(row)
    assert canonical_content_sha256(value) == live_sha256("", row["value"])
    # complete mode: the canonical is the hash of the full served object, the same the
    # committed row binds, null members and whole floats included.
    from server.settings import settings

    settings.memory_content_hash_mode = "complete"
    full = {"count": 1.0, "none": None, "keep": "x"}
    assert canonical_content_sha256(full) == served_content_sha256(full)
    assert canonical_content_sha256(full) == row_content_hash(_row(full))
    # A top-level array records the write-time full token; the committed row's stored
    # text has normalized the float, so its token differs — as the write gate pins.
    assert canonical_content_sha256([1.0]) == sha256_value([1.0])
    assert row_content_hash({"value": "[1]", "value_json": "{}"}) == sha256_value([1])


def test_canonical_content_sha256_follows_the_storage_authority(monkeypatch):
    # Under the ClickHouse authority the canonical is the mode's hash of the served
    # rendering; under the Postgres authority (which keeps the stored text in both
    # columns) it is the full served value — the token a Postgres head binds, not the
    # rendering a ClickHouse row would serve.
    value = {"a": 1, "b": None}
    assert canonical_content_sha256(value) == content_sha256_of(value)
    assert canonical_content_sha256(value) == served_content_sha256({"a": 1})
    from server.settings import settings

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    full = served_content_sha256(value)
    assert canonical_content_sha256(value) == full
    assert canonical_content_sha256(value) == row_content_hash(
        {"value": '{"a": 1, "b": null}', "value_json": '{"a": 1, "b": null}'}
    )
    assert canonical_content_sha256(value) != served_content_sha256({"a": 1})


def test_same_content_as_stored_binds_complete_content_only():
    value = {"a": 1, "b": None}
    full = sha256_value(value)
    canonical = canonical_content_sha256(value)
    assert full != canonical
    assert same_content_as_stored(value, full)
    assert not same_content_as_stored(value, canonical)
    assert not same_content_as_stored(value, "")
    assert not same_content_as_stored(value, sha256_value({"a": 2}))
    assert not same_content_as_stored({"a": 1}, full)
    # an array row keeps the write-time full token in its stored column
    assert same_content_as_stored([1.0], sha256_value([1.0]))
    assert not same_content_as_stored([1.0], sha256_value([1]))


@pytest.mark.parametrize("value", [{"keep": 1, "note": None}, {"keep": 1, "nested": {}}])
def test_projection_collision_is_not_a_restatement(value):
    old = {"keep": 1}
    assert content_sha256_of(value) == content_sha256_of(old)
    assert not same_content_as_stored(value, sha256_value(old))
