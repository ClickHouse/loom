"""A read serves the stored object verbatim: every member of the text.

The JSON column drops a null member, an empty object or an empty array, but `SERVED_VALUE`
serves the text itself when the JSON type casts it, so the value a row serves holds every
member as written. The column is served only for a text the cast refuses (a repeated key
or dotted path, a nested path the parser cannot read) or that is no object."""

import json

import pytest

from server.core.hashing import served_row_value, sha256_value


@pytest.mark.parametrize("omitted", [None, {}, {"empty": {}}])
def test_a_member_the_json_column_drops_is_served_verbatim(omitted):
    # The column holds no leaf for a null or empty member, yet the row serves the text
    # itself — the member is in the served value and its hash as written, because the
    # JSON type casts the text and SERVED_VALUE serves it verbatim.
    value = {"keep": 1, "omitted": omitted}
    row = {"value": json.dumps(value), "value_json": '{"keep":1}'}
    assert served_row_value(row) == value
    assert sha256_value(served_row_value(row)) == sha256_value(value)


@pytest.mark.parametrize("raw", ["", '"import summary"', "null"])
@pytest.mark.parametrize(
    "encoded", ['{"reasoning":"imported evidence"}', {"reasoning": "imported evidence"}]
)
def test_native_only_import_content_remains_readable(raw, encoded):
    assert served_row_value({"value": raw, "value_json": encoded}) == {
        "reasoning": "imported evidence"
    }


@pytest.mark.parametrize("value", ["plain text", '{"literal":null}', [1, None], False, 0, None])
def test_scalar_and_array_values_keep_their_encoding(value):
    assert served_row_value({"value": json.dumps(value), "value_json": "{}"}) == value


def test_empty_object_text_does_not_select_unrelated_native_content():
    assert served_row_value({"value": " {}", "value_json": '{"discarded":1}'}) == {}
