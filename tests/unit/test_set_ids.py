"""The one 64-bit id of a set of keys (`server.core.set_ids`): pinned vectors, and the same
id whatever the order or repetition of the keys."""

from __future__ import annotations

import hashlib

import pytest

from server.core.set_ids import set_id, set_id_sql


def _expected(*keys: str) -> int:
    text = "\n".join(sorted(set(keys))).encode("utf-8")
    return int.from_bytes(hashlib.sha256(text).digest()[:8], "big")


@pytest.mark.parametrize(
    "keys",
    [
        pytest.param(("r1#0",), id="one entry"),
        pytest.param(("r1#0", "r2#7", "user:ana@example.com"), id="entries and a person"),
        pytest.param(("équipe#3", "team#0"), id="non-ascii name"),
    ],
)
def test_the_id_is_the_first_eight_bytes_of_the_sorted_keys_hash(keys: tuple[str, ...]) -> None:
    assert set_id(keys) == _expected(*keys)
    assert 0 < set_id(keys) < 2**64


def test_order_and_repetition_do_not_change_the_id() -> None:
    assert set_id(["r2#0", "r1#0", "r2#0"]) == set_id(["r1#0", "r2#0"])
    assert set_id(iter(["b", "a"])) == set_id(("a", "b"))


def test_no_key_is_id_zero() -> None:
    assert set_id([]) == 0


def test_the_sql_twin_names_its_column() -> None:
    sql = set_id_sql("input_namespaces")
    assert sql.startswith("if(empty(input_namespaces), toUInt64(0), ")
    assert "arraySort(arrayDistinct(input_namespaces))" in sql
