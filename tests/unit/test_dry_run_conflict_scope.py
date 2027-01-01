"""A dry run's conflict check reads no row whose label carries items: `memory.set` passes
`per_item="none"` to `check_on_commit` and, under the Postgres authority, to `peer_rows`
exactly when `dry_run` is true, and each renders its reads under that ceiling."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, pg
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import conflicts, set_commit
from server.memory.domain.conflicts import ConflictResult


def _write(dry_run: bool) -> Any:
    body = MemorySetInput(
        org="acme", namespace="team", agent="a", memory_key="k", value="v", dry_run=dry_run
    )
    return SimpleNamespace(
        input=body,
        retyped_from="",
        memory_id="m1",
        new_sha="sha",
        serialized_value="v",
        embedding=[0.1, 0.2],
        memory_row={},
        existing=None,
        label=None,
        peer_rows=None,
        max_distance=0.0,
        held=False,
        stored_apart=False,
        stored_in="team",
    )


async def _cfg() -> Any:
    return SimpleNamespace(check_kwargs=lambda: {}, policy="newest_wins")


@pytest.mark.parametrize(("dry_run", "mode"), [(True, "none"), (False, None)])
@pytest.mark.parametrize("on_pg", [False, True])
async def test_a_dry_run_checks_under_no_per_item_rows(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool, mode: str | None, on_pg: bool
) -> None:
    asked: dict[str, Any] = {}

    async def check_on_commit(**kw: Any) -> ConflictResult:
        asked["check"] = kw["per_item"]
        return ConflictResult(verdict="clear", peers=[])

    async def peer_rows(**kw: Any) -> list[dict[str, Any]]:
        asked["peers"] = kw["per_item"]
        return []

    async def peer_distance(*a: Any) -> float:
        return 0.5

    monkeypatch.setattr(pg, "enabled", lambda: on_pg)
    monkeypatch.setattr(conflicts, "check_on_commit", check_on_commit)
    monkeypatch.setattr(conflicts, "peer_rows", peer_rows)
    monkeypatch.setattr(conflicts, "peer_distance", peer_distance)
    await set_commit._set_conflict_verdict(_write(dry_run), _cfg())
    assert asked["check"] == mode
    assert asked.get("peers", mode) == mode
    assert ("peers" in asked) is on_pg


@pytest.mark.parametrize(("per_item", "lets_in"), [("none", False), (None, True)])
async def test_the_check_reads_under_the_ceiling_it_is_given(
    monkeypatch: pytest.MonkeyPatch, per_item: Any, lets_in: bool
) -> None:
    seen: list[bool] = []

    async def scoped_and_pinned_peers(*a: Any, **kw: Any) -> list[dict[str, Any]]:
        seen.append(label_scope.lets_in_per_item())
        return []

    monkeypatch.setattr(conflicts, "_scoped_and_pinned_peers", scoped_and_pinned_peers)
    monkeypatch.setattr(conflicts, "get_client", lambda: None)
    await conflicts.peer_rows(
        org="acme",
        namespace="team",
        memory_type="semantic",
        memory_key="k",
        embedding=[0.1],
        max_distance=0.5,
        user_id="-",
        write_scope=(),
        per_item=per_item,
    )
    assert seen == [lets_in]
    assert label_scope.lets_in_per_item()


@pytest.mark.parametrize(("per_item", "lets_in"), [("none", False), (None, True)])
async def test_check_on_commit_reads_its_peers_under_that_ceiling(
    monkeypatch: pytest.MonkeyPatch, per_item: Any, lets_in: bool
) -> None:
    seen: list[bool] = []

    async def read_peers(*a: Any, **kw: Any) -> list[dict[str, Any]]:
        seen.append(label_scope.lets_in_per_item())
        return []

    async def without_erased(org: str, namespace: str, rows: Any) -> Any:
        return rows

    monkeypatch.setattr(conflicts, "_read_peers", read_peers)
    monkeypatch.setattr(conflicts, "without_erased", without_erased)
    got = await conflicts.check_on_commit(
        org="acme",
        namespace="team",
        agent="a",
        memory_type="semantic",
        memory_key="k",
        new_value="v",
        new_embedding=[0.1],
        new_user_id="-",
        resolved_threshold=0.9,
        resolved_policy="newest_wins",
        write_scope=(),
        per_item=per_item,
    )
    assert got.verdict == "clear" and seen == [lets_in]
