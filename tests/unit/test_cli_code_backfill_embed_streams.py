"""A full `loom code backfill --embed` indexes without an embedder, then the command's
own process fills the stubs on every CPU (`LocalEmbedder.share_cpus`). A repair still
embeds inline, and each of its workers takes a share. A hosted model's calls are left
as they are. A run without `--embed` builds no embedder at all."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
from typing import Any

import pytest

from server.cli import code_backfill
from server.core import ch
from server.embedding import embedder
from server.settings import settings
from tests.unit.code_fixtures import repo_config
from tests.unit.test_cli_backfill_second_pass import _PATHS, _backfill, _harness, _sized_host


class _Hosted:
    model_name, dim = "text-embedding-3-small", 1536


class _Local(_Hosted):
    model_name, dim = "local:bge-small", 384

    def __init__(self) -> None:
        self.shares: list[int] = []

    def share_cpus(self, processes: int) -> None:
        self.shares.append(processes)


def test_a_fill_settles_only_an_embedding_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    settled: list[str] = []

    async def fake(_repo: object, org: str, ns: str) -> str:
        settled.append(f"{org}/{ns}")
        return "ready"

    monkeypatch.setattr("server.code.app.index.bootstrap.settle_embedding_stage", fake)

    class _Repo:
        def __init__(self, stage: str) -> None:
            self.stage = stage

        async def get_state(self, _org: str, _ns: str, _key: str) -> str:
            return self.stage

    asyncio.run(code_backfill._settle_filled(_Repo("embedding"), "acme", "code"))
    asyncio.run(code_backfill._settle_filled(_Repo("error"), "acme", "code"))
    asyncio.run(code_backfill._settle_filled(_Repo("indexing"), "acme", "code"))
    assert settled == ["acme/code"]


def test_only_a_full_index_defers_its_embeddings() -> None:
    assert code_backfill._defer_embeddings(argparse.Namespace(embed=True, phase="index"))
    assert not code_backfill._defer_embeddings(argparse.Namespace(embed=True, phase="embed"))
    assert not code_backfill._defer_embeddings(argparse.Namespace(embed=False, phase="index"))
    assert not code_backfill._defer_embeddings(
        argparse.Namespace(embed=True, phase="index", paths_file="paths.txt")
    )
    assert not code_backfill._defer_embeddings(
        argparse.Namespace(embed=True, phase="index", languages=("ts",))
    )
    assert not code_backfill._defer_embeddings(
        argparse.Namespace(embed=True, phase="index", contract_facets=True)
    )
    assert not code_backfill._defer_embeddings(
        argparse.Namespace(embed=True, phase="index", embedding_model_suffix="-twin")
    )
    assert not code_backfill._defer_embeddings(
        argparse.Namespace(embed=True, phase="index", limit=20)
    )


def test_the_command_s_own_process_embeds_on_every_cpu(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    _harness(monkeypatch, tmp_path, ["a.py"])
    local = _Local()
    monkeypatch.setattr(embedder, "get_embedder", lambda: local)
    assert _backfill(embed=True, workers=4) == 0  # one batch: no worker starts
    assert local.shares == [1]  # the fill after the index, in this process


def test_a_process_that_starts_workers_fills_embeddings_after_they_finish(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    """The workers parse only. This process fills the stubs once they have finished."""

    class _Workers:
        async def index_batches(self, batches: list[tuple[int, list[str]]]) -> Any:
            for b, paths in batches:
                yield b, paths, code_backfill.index_counters(), ""

    _harness(monkeypatch, tmp_path, _PATHS)
    local = _Local()
    monkeypatch.setattr(embedder, "get_embedder", lambda: local)
    monkeypatch.setattr(
        code_backfill, "_workers_for", lambda *_a: contextlib.nullcontext(_Workers())
    )
    assert _backfill(embed=True, workers=4) == 0
    assert local.shares == [1]


def test_a_full_index_worker_parses_only(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    _harness(monkeypatch, tmp_path, ["a.py"])
    monkeypatch.setattr(ch, "get_client", lambda: None)
    local = _Local()
    monkeypatch.setattr(embedder, "get_embedder", lambda: local)
    args = argparse.Namespace(
        org="acme", namespace="code-x", embed=True, phase="index", workers=4, concurrency=2
    )
    run = asyncio.run(code_backfill.worker_run(args, "f" * 40, 2))
    assert run.embedder is None and local.shares == []


def test_a_repair_worker_embeds_on_its_share_among_the_workers_started(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    _harness(monkeypatch, tmp_path, ["a.py"])
    monkeypatch.setattr(ch, "get_client", lambda: None)
    local = _Local()
    monkeypatch.setattr(embedder, "get_embedder", lambda: local)
    args = argparse.Namespace(
        org="acme",
        namespace="code-x",
        embed=True,
        phase="index",
        paths_file="paths.txt",
        workers=4,
        concurrency=2,
    )
    # four asked for, two started: the run had two batches to hand out
    run = asyncio.run(code_backfill.worker_run(args, "f" * 40, 2))
    assert run.embedder is local and local.shares == [2]


def test_a_run_that_does_not_embed_or_embeds_with_a_hosted_model_shares_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    _harness(monkeypatch, tmp_path, ["a.py"])
    local = _Local()
    monkeypatch.setattr(embedder, "get_embedder", lambda: local)
    assert _backfill(embed=False) == 0
    assert local.shares == []
    monkeypatch.setattr(embedder, "get_embedder", _Hosted)
    assert _backfill(embed=True) == 0


def test_a_run_that_only_indexes_labels_its_rows_without_the_embedder_s_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without `--embed` the run sends no embedding call: its rows and its stub line carry
    the served model's label, read without building the embedder, which refuses for a
    missing key."""
    _harness(monkeypatch, tmp_path, ["a.py"])

    def refused() -> Any:
        raise embedder.EmbedderKeyMissing("text-embedding-3-large", "openai", "no key")

    labels: list[str] = []
    held = code_backfill._held_batch

    async def labelled(*a: Any, **k: Any) -> str:
        labels.append(k["embedding_model"])
        return await held(*a, **k)

    monkeypatch.setattr(code_backfill, "_held_batch", labelled)
    monkeypatch.setattr(embedder, "get_embedder", refused)
    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-large")
    monkeypatch.setattr(settings, "embedding_provider", "")
    assert _backfill(embed=False) == 0
    assert labels == ["text-embedding-3-large"]
    assert "stubs for model text-embedding-3-large;" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("cpus", "reuse_from", "indexed", "suffix", "workers"),
    [
        (8, "", False, "", 4),
        (16, "", False, "", 8),
        (8, "code-main", False, "", 4),
        (8, "code-x", False, "", 4),
        (8, "", True, "", 4),
        (8, "", True, "-twin", 1),
    ],
    ids=[
        "eight-cpus",
        "sixteen-cpus",
        "vectors-reused",
        "reuse-from-itself",
        "already-indexed",
        "twin-label",
    ],
)
def test_a_sized_run_starts_a_worker_only_for_eight_cpus_a_local_model_embeds_on(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: object,
    cpus: int,
    reuse_from: str,
    indexed: bool,
    suffix: str,
    workers: int,
) -> None:
    """A full `--embed` indexes before it embeds, so it is sized as a run that embeds
    nothing: four workers on eight CPUs, eight on sixteen. A twin label still embeds
    inline, so on eight CPUs it stays in this process. A run that copies its vectors
    from another namespace, and a later backfill of an indexed namespace, are sized
    the same way."""
    store, _ = _harness(monkeypatch, tmp_path, _PATHS)
    if indexed:
        store.state["git_head"] = "e" * 40
    counts = _sized_host(monkeypatch, cpus=cpus)
    cfg = repo_config(
        org="acme", namespace="code-x", git_dir=str(tmp_path), embed_reuse_from=reuse_from
    )
    monkeypatch.setattr(code_backfill, "_repo_cfg", lambda _a: cfg)
    monkeypatch.setattr(settings, "embedding_provider", "")
    local = _Local()
    monkeypatch.setattr(embedder, "get_embedder", lambda: local)
    assert _backfill(embed=True, workers=None, embedding_model_suffix=suffix) == 0
    assert counts == [workers]
