"""`code.branch.diff` skips a sibling whose store this process cannot name.

`readable_subset(skip_members=True)` acts only for an op that reads chunks; the overlap
read passed no op, so the skip was a no-op and one unreadable sibling failed the whole diff.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app import branch_diff, search_fanout


async def test_the_overlap_read_names_its_op_so_an_unreadable_sibling_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def readable_subset(org: str, namespaces: list[str], **kw: Any) -> tuple[list[str], list]:
        seen.update(kw)
        return [], []

    monkeypatch.setattr(search_fanout, "readable_subset", readable_subset)
    monkeypatch.setattr(branch_diff, "_siblings", lambda *a, **k: ["code-w-b1"])
    await branch_diff._overlaps(None, "acme", "code-w", "code-w-trunk", [], None, None, 1)  # type: ignore[arg-type]
    assert seen["op"] == "code.branch.diff" and seen["skip_members"] is True
