"""The configured candidate limit reaches the test-link reader."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from server.code.app.symbol import test_links
from server.settings.catalog import CodeSettings


def test_neighbor_default_preserves_the_candidate_limit() -> None:
    assert CodeSettings().code_test_neighbor_rows == 200


def test_neighbor_limit_accepts_the_query_parameter_maximum() -> None:
    limit = 2**32 - 1
    assert CodeSettings(code_test_neighbor_rows=limit).code_test_neighbor_rows == limit


@pytest.mark.parametrize("limit", [0, -1, 2**32])
def test_neighbor_limit_rejects_values_outside_the_query_parameter(limit: int) -> None:
    with pytest.raises(ValidationError):
        CodeSettings(code_test_neighbor_rows=limit)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 7, 200])
@pytest.mark.parametrize("walk_only", [False, True])
async def test_definition_links_reads_the_configured_limit(
    monkeypatch: pytest.MonkeyPatch, limit: int, walk_only: bool
) -> None:
    monkeypatch.setattr(test_links.settings, "code_test_neighbor_rows", limit)
    repo = SimpleNamespace(functions_for_paths=AsyncMock(return_value=[]))
    linked = test_links.Links()
    read_links = AsyncMock(return_value=linked)
    monkeypatch.setattr(test_links, "link_tests", read_links)
    row = {"path": "src/model.py", "symbol_id": "model", "kind": "function"}

    found, paths, actual = await test_links.definition_links(
        repo, "org", "ns", [row], depth=2, walk_only=walk_only
    )

    assert found == [row]
    assert paths == ["src/model.py"]
    assert actual is linked
    read_links.assert_awaited_once_with(
        repo,
        "org",
        "ns",
        [row],
        [row],
        depth=2,
        read_limit=test_links.READ_LIMIT,
        neighbors=limit,
        walk_only=walk_only,
    )
