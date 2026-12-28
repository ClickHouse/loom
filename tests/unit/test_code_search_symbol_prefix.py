"""An exact symbol hit must stay in the requested folder before reading source."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from tests.unit.test_code_search_symbol_bodies import SourceRepo, lookup


@pytest.mark.parametrize("bodies", ["none", "auto", "paths", "preview"])
@pytest.mark.parametrize("query", ["a.b::Outer.Reader.run", "read_item"])
async def test_exact_symbol_excludes_out_of_prefix_names(
    bodies: str, query: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = SourceRepo(query, "def read_item():\n    return 1\n", path="outside/module.py")
    (row,) = await repo.symbols_by_name("org", "code-repo", query)
    stored = query.upper() if query.islower() else query

    async def candidates(
        org: str, ns: str, name: str, *, path_prefix: str = ""
    ) -> list[dict[str, Any]]:
        return [dict(row, qualified_name=stored)] if name == stored else []

    symbols = AsyncMock(side_effect=candidates)
    monkeypatch.setattr(repo, "symbols_by_name", symbols)
    monkeypatch.setattr(repo, "scope_file_count", AsyncMock(return_value=0), raising=False)
    result = await lookup(repo, bodies=bodies, path_prefix="other/", top_k=1)
    assert result.abstain and not result.units
    assert repo.reads == []
    assert [c.args[2] for c in symbols.await_args_list] == (
        [query] if stored == query else [query, stored]
    )
    assert all(c.kwargs["path_prefix"] == "other/" for c in symbols.await_args_list)
