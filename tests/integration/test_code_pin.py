"""Pinning a shared branch, and the newest member row of a chunk under two models."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import repo_registry as reg
from server.code.app.index import store_pin
from server.code.domain.index import repos
from server.code.store.index import CodeRepo
from server.code.store.index.content_store import write_chunk_rows
from server.code.store.index.rows import build_row, version_now
from server.core.errors import ValidationError
from tests.integration.test_code_content_store_live import IDS, MODEL, ORG, _row
from tests.unit.code_fixtures import repo_config

TAG = os.urandom(4).hex()
STORE = f"crs-{TAG}" + "1" * 16


@pytest.fixture
async def pin_env(ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    from server.core.ch import get_client
    from server.settings import settings

    await get_client().connect()
    ns = f"pin-{os.urandom(4).hex()}"
    monkeypatch.setattr(repos, "_content_stores", {(ORG, ns): STORE})
    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path))
    monkeypatch.setattr(reg, "refresh_db_repos", AsyncMock(return_value=[]))
    written: list[dict[str, Any]] = []

    async def insert_row(self: Any, row: dict[str, Any]) -> None:
        written.append(row)

    monkeypatch.setattr(CodeRepo, "insert_code_repo_row", insert_row)
    repo = CodeRepo()
    await repo.set_state(ORG, ns, "git_head", "a" * 40)
    cfg = repo_config(org=ORG, namespace=ns, repo="x/y", content_store=STORE)
    return repo, cfg, written, monkeypatch


async def test_a_second_pin_does_not_bring_back_a_chunk_the_first_try_copied(pin_env: Any) -> None:
    repo, cfg, written, monkeypatch = pin_env
    ns = cfg.namespace
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value={"org": ORG, "namespace": ns}))
    await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])
    # a first try copied chunk 1 and was cut short; a commit deleted it since
    await repo.insert_rows("code_chunks", [{**_row(ns, 1, "a.py", 5, "one"), "version": 5}])

    assert await store_pin.pin(cfg) == 1

    rows = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String} AND namespace = {n:String}",
        {"o": ORG, "n": ns},
    )
    assert {str(r["chunk_id"]) for r in rows} == {IDS[0]}
    assert written[0]["content_store"] == ""


async def test_a_pin_without_a_registry_row_changes_nothing(pin_env: Any) -> None:
    repo, cfg, written, monkeypatch = pin_env
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value=None))
    with pytest.raises(ValidationError):
        await store_pin.pin(cfg)
    assert written == []


async def test_a_pin_waits_for_the_pass_of_the_branch(pin_env: Any) -> None:
    from server.code.app.index.entry_lock import EntryLockHeld, pass_lease

    repo, cfg, written, monkeypatch = pin_env
    monkeypatch.setattr(reg, "live_row", AsyncMock(return_value={"org": ORG}))
    async with pass_lease("code_refresh", ORG, cfg.namespace):
        with pytest.raises(EntryLockHeld):
            await store_pin.pin(cfg)
    assert written == []


async def test_a_member_row_of_another_model_hides_nothing_of_this_ones(pin_env: Any) -> None:
    repo, cfg, _written, _mp = pin_env
    ns = cfg.namespace
    await write_chunk_rows(repo, ORG, ns, new=[_row(ns, 0, "a.py", 1, "zero")])

    def other_model(tombstoned: bool, version: int) -> dict[str, Any]:
        live = build_row(
            "code_chunk_members",
            org=ORG,
            namespace=ns,
            embedding_model="other",
            path="a.py",
            chunk_id=IDS[0],
            version=version,
        )
        return {**live, "tombstoned_at": live["created_at"] if tombstoned else None}

    async def read() -> list[str]:
        return [r["content"] for r in await repo.chunks_for_paths(ORG, ns, MODEL, ["a.py"])]

    await repo._fenced_insert("loom.code_chunk_members", [other_model(True, 1)])
    assert await read() == ["zero"], "an older tombstone under another model hides nothing"
    await repo._fenced_insert("loom.code_chunk_members", [other_model(True, version_now() + 10**9)])
    assert await read() == ["zero"], "nor does a newer one: a chunk's id has no model in it"
