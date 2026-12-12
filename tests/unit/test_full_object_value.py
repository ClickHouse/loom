"""What the JSON column drops is not served: a read serves the column's object.

A null member, an empty object or an empty array has no leaf in the JSON column, so the
value a row serves (`served_row_value`) holds no such member; the stored text only
re-spells the strings of the column's object. A column that is not the object of its
text (a restore, a repeated key) serves the text's own object."""

import json

import pytest

from server.core.hashing import served_row_value, sha256_value


@pytest.mark.parametrize("omitted", [None, {}, {"empty": {}}])
def test_a_member_the_json_column_drops_is_not_served(omitted):
    # The column holds no leaf for a null or empty member, so the row serves the
    # column's object — the member is gone from the served value and its hash, even
    # though the stored text still carries it.
    value = {"keep": 1, "omitted": omitted}
    row = {"value": json.dumps(value), "value_json": '{"keep":1}'}
    assert served_row_value(row) == {"keep": 1}
    assert sha256_value(served_row_value(row)) == sha256_value({"keep": 1})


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
