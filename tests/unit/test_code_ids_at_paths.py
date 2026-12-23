"""`ids_at_paths` reads the ids of the (path, qualified name) pairs it is asked for, and
with `members` of what is declared inside them in the same file, never a definition of one
asked name in the file of another, however the pairs are cut into statements and pages."""

from __future__ import annotations

from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.code.store import index as m
from server.code.store.index import symbols
from server.core.ch_params import FIELD_BYTES
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

A, B = "src/a.cc", "src/b.cc"
# (path, qualified name, symbol id): both files define `Rules`, and `Rules` of `a.cc` has
# an id from before a change of its signature
_ROWS = [
    (A, "Rules", "a0"),
    (A, "Rules", "a1"),
    (A, "Rules::check", "a2"),
    (A, "Rules.limit", "a3"),
    (B, "Billing", "b1"),
    (B, "Billing::total", "b2"),
    (B, "Rules", "b3"),
    (B, "Rules::check", "b4"),
]
_ASKED = [(A, "Rules"), (B, "Billing")]


def _repo(ch: Any) -> m.CodeRepo:
    repo = m.CodeRepo.__new__(m.CodeRepo)
    repo._ch = ch
    return repo


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("members", [False, True])
@pytest.mark.parametrize(("places", "page"), [(symbols.IDS_PLACES, symbols.IDS_PAGE), (1, 1)])
async def test_only_the_asked_pairs_are_read_however_the_read_is_cut(
    monkeypatch: pytest.MonkeyPatch, members: bool, places: int, page: int
) -> None:
    """Fails when the read crosses the asked paths with the asked names: `Rules` of `b.cc`
    (and with `members` its `Rules::check`) comes back for `(a.cc, Rules)` and
    `(b.cc, Billing)` when the two pairs share a statement, and not when they do not."""
    monkeypatch.setattr(symbols, "IDS_PLACES", places)
    monkeypatch.setattr(symbols, "IDS_PAGE", page)
    values = ", ".join(f"('o', 'ns', 'treesitter', '{q}', '{i}', '{p}')" for p, q, i in _ROWS)
    ch = LocalCH(
        ddl("code_symbols"),
        "INSERT INTO loom.code_symbols (org, namespace, tier, qualified_name, symbol_id, path) "
        f"VALUES {values}",
    )
    found = await _repo(ch).ids_at_paths("o", "ns", _ASKED, members=members)
    expected = {(A, "Rules"): ["a0", "a1"], (B, "Billing"): ["b1"]}
    if members:
        expected |= {(A, "Rules::check"): ["a2"], (A, "Rules.limit"): ["a3"]}
        expected |= {(B, "Billing::total"): ["b2"]}
    assert found == expected


class _CH:
    def __init__(self) -> None:
        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.params.append(dict(params or {}))
        return []


@pytest.mark.parametrize("members", [False, True])
async def test_long_pairs_are_bound_in_parts_that_each_fit_a_field(members: bool) -> None:
    """Fails when a statement binds a list longer than one form field, or a pair is bound
    in no statement or in two."""
    ch = _CH()
    asked = [(f"src/{'d' * 400}/{i}.cc", f"Rules{i}") for i in range(300)]
    await _repo(ch).ids_at_paths("o", "ns", asked, members=members)
    assert len(ch.params) > 1
    assert sorted(pair for p in ch.params for pair in p["places"]) == sorted(asked)
    lists = [p[k] for p in ch.params for k in ("places", "paths") if k in p]
    assert all(len(format_bind_value(bound).encode()) <= FIELD_BYTES for bound in lists)
