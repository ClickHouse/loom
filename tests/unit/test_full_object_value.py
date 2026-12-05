"""Stored object text preserves members missing from native JSON rendering."""

import json

import pytest

from server.core.hashing import served_row_value, sha256_value


@pytest.mark.parametrize("omitted", [None, {}, {"empty": {}}])
def test_object_text_is_authoritative_over_native_projection(omitted):
    value = {"keep": 1, "omitted": omitted}
    row = {"value": json.dumps(value), "value_json": '{"keep":1}'}
    assert served_row_value(row) == value
    assert sha256_value(served_row_value(row)) != sha256_value({"keep": 1})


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
