"""Served heads never widen a delete: a forget entry's link to a head its candidates lack
retires nothing (`user_corrections.without_head_links`), while its own key, its links to
candidate rows and its words resolve as before. In each case the head is agent B's
`package_manager`. CH-free."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.app import handlers, pipeline
from server.memory.app import user_corrections as app
from server.memory.app.pipeline_state import WorkflowState

HEAD = {
    "memory_key": "package_manager",
    "value": "Install packages with npm.",
    "content_sha256": "a" * 64,
    "scope": "everywhere",
}
EDITOR = {"memory_key": "user_editor", "value": "User edits code in Vim as their editor choice."}


@pytest.fixture
def deleted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    keys: list[str] = []

    async def delete(input: Any) -> Any:
        keys.append(input.memory_key)
        return NS(tombstoned=True)

    async def no_more(state: Any, requests: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(handlers, "handle_memory_delete", delete)
    monkeypatch.setattr(pipeline, "_fetch_for_forget_requests", no_more)
    return keys


def _state(
    heads: list[dict[str, str]], existing: list[dict[str, str]], **over: Any
) -> WorkflowState:
    base: dict[str, Any] = dict(
        org="o",
        namespace="n",
        agent="agent-a",
        session_id="S-1",
        messages=[{"role": "user", "content": "ok"}],
        extra_tags=["source:claude-code"],
        existing_memories=existing,
        served_heads=heads,
    )
    return WorkflowState(**{**base, **over})


def _forget(key: str, value: str, links: list[str]) -> dict[str, Any]:
    return {"key": key, "value": value, "forget": True, "linked_keys": links}


async def test_forget_keeps_other_agents_served_head(deleted: list[str]) -> None:
    entry = _forget(
        "user_editor_forget", "User asked to forget their editor choice.", ["package_manager"]
    )
    _, keys, _ = await pipeline._forget_plan(_state([HEAD], [EDITOR]), [entry])
    assert "package_manager" not in keys and "package_manager" not in deleted
    assert "user_editor" in keys and "user_editor" in deleted
    # The same reply in an undeclared capture, where the row is no head, follows the link.
    _, plain, _ = await pipeline._forget_plan(_state([], [EDITOR]), [entry])
    assert "package_manager" in plain


@pytest.mark.parametrize("links", [[], ["package_manager"]])
async def test_forget_entry_keyed_like_head_still_retired(
    deleted: list[str], links: list[str]
) -> None:
    entry = _forget("package_manager", "User asked to forget the package manager rule.", links)
    _, keys, _ = await pipeline._forget_plan(_state([HEAD], [EDITOR]), [entry])
    assert "package_manager" in keys
    _, plain, _ = await pipeline._forget_plan(_state([], [EDITOR]), [entry])
    assert keys == plain


async def test_replacement_link_to_head_retires_nothing(deleted: list[str]) -> None:
    said = [{"role": "user", "content": "Forget the npm thing, I use pnpm now."}]
    fact = {
        "key": "package_manager_pnpm",
        "value": "User installs packages with pnpm now.",
        "source_message_indices": [0],
        "linked_keys": ["package_manager"],
    }
    _, keys, keep = await pipeline._forget_plan(_state([HEAD], [], messages=said), [fact])
    assert "package_manager" not in keys and "package_manager" not in deleted
    assert "package_manager_pnpm" in keep


async def test_forget_retires_head_in_candidates(deleted: list[str]) -> None:
    own = {"memory_key": "package_manager", "value": "Install packages with npm."}
    entry = _forget(
        "tooling_forget", "User asked to forget the npm install rule.", ["package_manager"]
    )
    _, keys, _ = await pipeline._forget_plan(_state([HEAD], [own]), [entry])
    assert "package_manager" in keys and "package_manager" in deleted


def test_without_head_links_copies() -> None:
    entry = _forget("x_forget", "forget it", ["package_manager", "user_editor"])
    fact = {"key": "f", "value": "v", "linked_keys": ["package_manager"]}
    entries = [entry, fact]
    assert app.without_head_links(entries, [], {"user_editor"}) is entries
    out = app.without_head_links(entries, [{**HEAD, "memory_key": "Package-Manager"}], set())
    assert out[0]["linked_keys"] == ["user_editor"]
    assert out[1] is fact  # a fact that asks no forget keeps its links
    assert entry["linked_keys"] == ["package_manager", "user_editor"]  # not changed
    # A head the candidates also hold keeps its link.
    kept = app.without_head_links(entries, [HEAD], {"package_manager"})
    assert kept is entries
