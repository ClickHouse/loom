"""Dependency replay must resolve sibling sources at the revision it measures."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from bench import code_dependents_replay as replay
from server.code.app.index import ingest, ingest_resolve, pass_commit
from server.code.app.index.ingest_stats import FileIngestStats
from server.core.ch import query_tag
from server.settings import settings


async def test_index_and_settle_read_siblings_at_the_snapshot() -> None:
    paths = ["src/Caller.java", "src/Helper.java"]
    git = SimpleNamespace(
        ls_tree=AsyncMock(return_value=paths), show_file=AsyncMock(return_value=b"")
    )
    reads = []

    async def capture(*args: Any, path: str, edges_only: bool, **kwargs: Any) -> FileIngestStats:
        reads.append((edges_only, path, ingest_resolve._GIT_TEXT_SOURCE.get()))
        return FileIngestStats(path=path)

    with ingest_resolve.git_text_source("outer", "head"):
        for revision in ("base", "truth"):
            reads.clear()
            result = await replay.full_index(
                SimpleNamespace(set_state=AsyncMock()),
                git,
                capture,
                org="o",
                ns="ns",
                git_dir="mirror",
                sha=revision,
                prefixes=("src/",),
                model="fake",
                concurrency=2,
                label="test",
            )
            assert result["errors"] == 0
            assert sorted(reads) == [
                (phase, path, ("mirror", revision)) for phase in (False, True) for path in paths
            ]
            assert ingest_resolve._GIT_TEXT_SOURCE.get() == ("outer", "head")


async def test_replay_uses_each_new_commit_and_restores_the_outer_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = argparse.Namespace(
        org="o",
        namespace="ns",
        run_tag="",
        state_dir=tmp_path,
        git_dir="mirror",
        model="fake",
        prefixes=("src/",),
    )
    state = replay.State(base_sha="base", replay_shas=["first", "second"])
    reads = []

    write = AsyncMock(return_value=FileIngestStats(path="src/Caller.java"))
    monkeypatch.setattr(ingest, "ingest_file", write)

    async def commit(*pos: Any, **kwargs: Any) -> None:
        await kwargs["ingest_file"](
            path="src/Caller.java",
            embedder=kwargs["embedder"],
            embedding_model=kwargs["embedder"].model_name,
        )
        reads.append(ingest_resolve._GIT_TEXT_SOURCE.get())
        if len(reads) == 2:
            raise RuntimeError("interrupted")

    monkeypatch.setattr(pass_commit, "_ingest_commit", commit)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", False)
    with query_tag("test"), ingest_resolve.git_text_source("outer", "head"):
        with pytest.raises(RuntimeError, match="interrupted"):
            await replay.phase_replay(
                args, state, "b", SimpleNamespace(set_state=AsyncMock()), object()
            )
        assert ingest_resolve._GIT_TEXT_SOURCE.get() == ("outer", "head")
    assert reads == [("mirror", "first"), ("mirror", "second")]
    assert state.progress["b"] == 1
    assert write.await_count == 2
    for call in write.await_args_list:
        assert call.kwargs["embedding_model"] == args.model
        assert call.kwargs["embedder"] is None
