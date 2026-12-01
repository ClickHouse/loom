"""`loom code backfill --embed` gives a local model each process's share of the CPUs to
embed on, as one-thread streams; a hosted model's calls are left as they are."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
from typing import Any

import pytest

from server.cli import code_backfill
from server.core import ch
from server.embedding import embedder
from tests.unit.test_cli_backfill_second_pass import _PATHS, _backfill, _harness


class _Hosted:
    model_name, dim = "text-embedding-3-small", 1536


class _Local(_Hosted):
    model_name, dim = "local:bge-small", 384

    def __init__(self) -> None:
        self.shares: list[int] = []

    def one_thread_streams(self, processes: int) -> None:
        self.shares.append(processes)


def test_the_command_s_own_process_embeds_on_every_cpu(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    _harness(monkeypatch, tmp_path, ["a.py"])
    local = _Local()
    monkeypatch.setattr(embedder, "get_embedder", lambda: local)
    assert _backfill(embed=True, workers=4) == 0  # one batch: no worker starts
    assert local.shares == [1]


def test_a_process_that_starts_workers_sets_no_streams_of_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    """The workers embed, so the command's own process logs no stream count."""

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
    assert local.shares == []


def test_a_worker_embeds_on_its_share_among_the_workers_started(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    _harness(monkeypatch, tmp_path, ["a.py"])
    monkeypatch.setattr(ch, "get_client", lambda: None)
    local = _Local()
    monkeypatch.setattr(embedder, "get_embedder", lambda: local)
    args = argparse.Namespace(org="acme", namespace="code-x", embed=True, workers=4, concurrency=2)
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
