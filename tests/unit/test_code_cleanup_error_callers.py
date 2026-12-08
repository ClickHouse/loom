"""CLI and worker callers count failed cleanup before successful skips."""

from __future__ import annotations

import argparse
import asyncio
from types import SimpleNamespace

import pytest

from server.cli import code_backfill
from server.code.app.index import ingest, ingest_pass, pass_commit
from server.code.app.index.denylist import Denylist
from server.code.app.index.gitrepo import BlobTooLarge
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.app.index.pass_budget import CodeIngestResult
from tests.unit.code_fixtures import repo_config
from tests.unit.test_cli_backfill_second_pass import _backfill
from tests.unit.test_cli_code_backfill_commit import _moved
from tests.unit.test_code_tombstone_file import PATH, _Repo


def _run(repo):
    repo.parsed = {}
    return code_backfill._Run(
        repo=repo,
        cfg=repo_config(org="o", namespace="n"),
        args=argparse.Namespace(),
        org="o",
        ns="n",
        head="a" * 40,
        model_name="m",
        embedder=SimpleNamespace(model_name="m"),
        denylist=Denylist(patterns=(PATH,)),
        sem=asyncio.Semaphore(1),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["guards", "misses"])
async def test_cli_refusal_counts_cleanup_failure_and_then_successful_retry(failure, capsys):
    repo = _Repo(fail=failure)
    run = _run(repo)
    await run.one(repo, PATH, b"code")
    assert run.counters["errors"] == 1
    assert run.counters.get("excluded", 0) == 0
    assert "code_files" not in repo.inserted
    assert PATH in capsys.readouterr().err
    repo.fail = ""
    await run.one(repo, PATH, b"code")
    assert run.counters["errors"] == 1
    assert run.counters["excluded"] == 1
    assert repo.inserted["code_files"][0]["tombstoned_at"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["guards", "misses"])
async def test_cli_deleted_file_counts_cleanup_failure_and_then_successful_retry(failure, capsys):
    repo = _Repo(fail=failure)
    run = _run(repo)

    async def identities(*_args):
        return [(PATH, "", "")]

    repo.file_identities = identities
    counters = code_backfill.index_counters()
    await code_backfill._retire_gone(run, [], counters)
    assert counters["errors"] == 1
    assert counters.get("retired", 0) == 0
    assert "code_files" not in repo.inserted
    assert PATH in capsys.readouterr().err
    repo.fail = ""
    await code_backfill._retire_gone(run, [], counters)
    assert counters["errors"] == 1 and counters["retired"] == 1
    assert repo.inserted["code_files"][0]["tombstoned_at"] is not None


@pytest.mark.asyncio
async def test_cli_oversize_refusal_counts_cleanup_error():
    repo = _Repo(fail="misses")
    stats = await ingest.record_oversize(
        repo,
        "o",
        "n",
        path=PATH,
        too_large=BlobTooLarge(PATH, 100, "b" * 40, 10, b"code"),
        commit_sha="a" * 40,
        embedding_model="m",
        denylist=Denylist(patterns=(PATH,)),
    )
    counters = code_backfill.index_counters()
    code_backfill._count_record(counters, stats)
    assert counters["errors"] == 1 and counters.get("excluded", 0) == 0
    assert "code_files" not in repo.inserted


def test_cli_successful_policy_and_size_skips_remain_successful():
    counters = code_backfill.index_counters()
    code_backfill._count_record(counters, FileIngestStats(path=PATH, excluded="excluded: path"))
    code_backfill._count_record(counters, FileIngestStats(path=PATH, error="skipped: size"))
    assert counters["errors"] == 0 and counters["excluded"] == 1 and counters["files"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["guards", "misses"])
async def test_reconcile_counts_only_successful_deleted_file_cleanup(failure, monkeypatch):
    repo = _Repo(fail=failure)
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder", lambda: SimpleNamespace(model_name="m")
    )
    cfg = repo_config(org="o", namespace="n")
    assert await ingest_pass._tombstone_gone(repo, cfg, [PATH]) == []
    assert "code_files" not in repo.inserted
    repo.fail = ""
    (retried,) = await ingest_pass._tombstone_gone(repo, cfg, [PATH])
    assert not retried.error
    assert repo.inserted["code_files"][0]["tombstoned_at"] is not None


def test_small_backfill_returns_failure_then_success_on_cleanup_retry(
    monkeypatch, tmp_path, capsys
):
    store, _plan, _retired = _moved(monkeypatch, tmp_path)
    failed = True

    async def cleanup(_repo, org, ns, *, path, embedding_model):
        if failed:
            return FileIngestStats(path=path, error="edges: ConnectionError")
        store.live.remove(path)
        return FileIngestStats(path=path)

    monkeypatch.setattr(ingest, "tombstone_file", cleanup)
    assert _backfill() == 1
    assert "retired 0 of 2" in capsys.readouterr().out
    assert "src/gone.py" in store.live
    failed = False
    assert _backfill() == 0
    assert "src/gone.py" not in store.live and "docs/old.md" not in store.live


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["delete", "ordinary", "oversize"])
@pytest.mark.parametrize("failure", ["", "guards", "misses"], ids=["healthy", "guards", "misses"])
async def test_commit_counts_failed_cleanup_before_skipping(operation, failure):
    repo = _Repo(fail=failure)
    repo.parsed = {}
    result = CodeIngestResult()
    await pass_commit._ingest_round_files(
        repo,
        "o",
        "n",
        "a" * 40,
        [SimpleNamespace(path=PATH, status="D" if operation == "delete" else "A")],
        {PATH: b"code"},
        oversize={PATH: BlobTooLarge(PATH, 100, "b" * 40, 10, b"code")}
        if operation == "oversize"
        else {},
        embedder=SimpleNamespace(model_name="m"),
        llm=None,
        describe=False,
        embed_reuse_from="",
        denylist=Denylist(patterns=(PATH,)),
        result=result,
        ingest_file=ingest.ingest_file,
        tombstone_file=ingest.tombstone_file,
        changed_paths=[],
        changed_symbols=[],
        file_stats=[],
    )
    assert result.files_errored == bool(failure)
    assert result.files_excluded == int(operation != "delete" and not failure)
    if failure:
        assert "code_files" not in repo.inserted
    else:
        assert repo.inserted["code_files"][0]["tombstoned_at"] is not None
