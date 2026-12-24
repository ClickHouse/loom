"""The one 64-bit id of a set of keys (`server.core.set_ids`): pinned vectors, and the same
id whatever the order or repetition of the keys."""

from __future__ import annotations

import pytest

from server.core.set_ids import set_id, set_id_sql


# Literal ids: a stored label set keeps its id, so a change to the hash, the separator, the
# byte order or the slice must fail here.
@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        pytest.param(("r1#0",), 18381034133430244273, id="one entry"),
        pytest.param(
            ("r1#0", "r2#7", "user:ana@example.com"),
            17709971877083667474,
            id="entries and a person",
        ),
        pytest.param(("équipe#3", "team#0"), 5074992384217220332, id="non-ascii name"),
    ],
)
def test_pinned_ids(keys: tuple[str, ...], expected: int) -> None:
    assert set_id(keys) == expected


def test_order_and_repetition_do_not_change_the_id() -> None:
    assert set_id(["r2#0", "r1#0", "r2#0"]) == set_id(["r1#0", "r2#0"])
    assert set_id(iter(["b", "a"])) == set_id(("a", "b"))


def test_no_key_is_id_zero() -> None:
    assert set_id([]) == 0


def test_the_sql_twin_names_its_column() -> None:
    sql = set_id_sql("input_namespaces")
    assert sql.startswith("if(empty(input_namespaces), toUInt64(0), ")
    assert "arraySort(arrayDistinct(input_namespaces))" in sql
