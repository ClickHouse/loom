"""The embed phase of `loom code backfill` serves a member whose sibling in the store is
waiting for the sweep to move it out (an outside grant or a closed join policy reached it):
the sibling cannot read the store, and its counts wait for the move."""

from __future__ import annotations

import argparse
from typing import Any

import pytest

from server.cli import code_backfill
from server.core.errors import IndexingError
from tests.unit.test_cli_backfill_embed_store_member import (  # noqa: F401
    _Repo,
    _world,
)


async def test_the_embed_phase_serves_a_member_whose_sibling_cannot_read_the_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Siblings(_Repo):
        async def published_chunks_behind(self, org: str, ns: str) -> bool:
            if ns == "dev":
                raise IndexingError("dev is moving out of its store")
            return True

    republished: list[str] = []

    async def republish(_repo: Any, org: str, name: str) -> None:
        republished.append(name)

    monkeypatch.setattr(code_backfill, "_republish_counts", republish)
    args = argparse.Namespace(org="o")
    assert await code_backfill._backfill_embed(_Siblings({}), "o", "main", args) == 0
    assert "main" in republished
