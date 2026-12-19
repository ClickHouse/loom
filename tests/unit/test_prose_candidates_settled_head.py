"""`prose_candidates._settled_head` reads a commit cursor as a commit under way only while the
cursor names the published head as its base: a cursor a pass left behind after it moved
`git_head` (it writes the head first and clears the cursor second) does not hold the head."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import prose_candidates as pc

HEAD = "a" * 40
NEXT = "b" * 40
CFG: Any = SimpleNamespace(git_branch="main")


@pytest.fixture(autouse=True)
def _settled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pc, "published_clone_head", lambda state, branch: HEAD)
    monkeypatch.setattr(pc, "mirror_fetch_overdue", lambda updated_at: False)
    monkeypatch.setattr(pc, "failing_tiers", lambda state, cfg, ingest_lag: [])


def _state(slice_value: str | None) -> dict[str, Any]:
    state: dict[str, Any] = {"git_head": {"value": HEAD}, "clone_head": {}}
    if slice_value is not None:
        state[pc.SLICE_KEY] = {"value": slice_value}
    return state


@pytest.mark.parametrize("cursor", [None, ""])
def test_no_cursor_leaves_the_head_settled(cursor: str | None) -> None:
    assert pc._settled_head(_state(cursor), CFG) == HEAD


def test_a_cursor_on_top_of_the_head_is_a_commit_under_way() -> None:
    assert pc._settled_head(_state(f"{HEAD}..{NEXT}:3"), CFG) == ""


def test_a_cursor_left_behind_after_the_head_moved_is_not_a_commit_under_way() -> None:
    assert pc._settled_head(_state(f"{NEXT}..{HEAD}:1"), CFG) == HEAD
