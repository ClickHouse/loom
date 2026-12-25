"""`set_ids.set_id_sql` in a real ClickHouse gives `set_ids.set_id`'s id for the same
set: empty, repeated, unordered and non-ASCII keys included."""

from __future__ import annotations

import random
from collections.abc import Iterator
from typing import Any

import pytest

from server.core.set_ids import set_id, set_id_sql
from tests.integration._resources import ch_client_from_env

_ALPHABET = "abcxyz019#:-_.@éßø€中𝔸"


@pytest.fixture
def raw() -> Iterator[Any]:
    client = ch_client_from_env()
    try:
        yield client
    finally:
        client.close()


def _sets(n: int) -> list[list[str]]:
    rng = random.Random(7)
    out: list[list[str]] = [[], ["r1#0"], ["r1#0", "r1#0"], ["b#0", "a#0"], ["", "a#0"]]
    while len(out) < n:
        keys = [
            "".join(rng.choices(_ALPHABET, k=rng.randint(1, 12))) for _ in range(rng.randint(0, 9))
        ]
        out.append(keys + rng.sample(keys, k=min(len(keys), 2)))
    return out


def test_the_sql_id_is_the_python_id(raw: Any) -> None:
    sets = _sets(500)
    rows = raw.query(
        f"SELECT keys, {set_id_sql('keys')} FROM "
        "(SELECT arrayJoin({sets:Array(Array(String))}) AS keys)",
        parameters={"sets": sets},
    ).result_rows
    assert len(rows) == len(sets)
    for keys, got in rows:
        assert int(got) == set_id(keys), keys
