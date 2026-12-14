"""CLI and worker callers count failed cleanup before successful skips."""

from __future__ import annotations

import argparse
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.cli import code_backfill
from server.code.app.index import ingest, ingest_chunks, ingest_pass, pass_commit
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
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is None
    assert repo.inserted["code_files"][-1]["blob_sha"] == "0" * 40
    assert PATH in capsys.readouterr().err
    repo.fail = ""
    await run.one(repo, PATH, b"code")
    assert run.counters["errors"] == 1
    assert run.counters["excluded"] == 1
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["guards", "misses"])
async def test_cli_edge_refusal_keeps_failed_cleanup_owed(failure):
    repo = _Repo(fail=failure)
    run = _run(repo)
    await run.edge_one(repo, PATH, b"code")
    assert run.edges["errors"] == 1
    assert run.edges["files"] == 0
    assert code_backfill.write_failed(run.edges)
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is None
    assert repo.inserted["code_files"][-1]["blob_sha"] == "0" * 40
    repo.fail = ""
    run.edges = code_backfill.edge_counters()
    await run.edge_one(repo, PATH, b"code")
    assert not code_backfill.write_failed(run.edges)
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is not None


@pytest.mark.asyncio
async def test_cli_chunk_failure_keeps_index_batch_retryable(monkeypatch):
    from tests.unit.test_code_ingest_errors import _StubRepo

    repo = _StubRepo()
    run = _run(repo)
    run.denylist = None

    def fail(*args, **kwargs):
        raise RecursionError("chunks unavailable")

    monkeypatch.setattr(ingest_chunks, "_chunks_for", fail)
    await run.one(repo, "src/a.cpp", b"int f() { return 1; }\n")
    assert run.counters["errors"] == 1
    assert run.counters["files"] == 0
    assert code_backfill.write_failed(run.counters)
    assert repo.file_rows() == []


def test_retryable_second_pass_keeps_owed_and_watermark(monkeypatch, tmp_path):
    from tests.unit.test_cli_backfill_second_pass import _harness

    store, _plan = _harness(monkeypatch, tmp_path, ["src/a.py"])
    failed = True

    async def second(*args, **kwargs):
        return (
            {"files": 0, "edges": 0, "errors": 1, "retryable": 1}
            if failed
            else {"files": 1, "edges": 0, "errors": 0}
        )

    monkeypatch.setattr(code_backfill, "_second_edge_pass", second)
    assert _backfill() == 1
    assert store.state["backfill_edges_owed:index"] == "first-backfill"
    assert "git_head" not in store.state
    assert store.state["backfill_cursor:index"] == "1"
    failed = False
    assert _backfill() == 0
    assert store.state["backfill_edges_owed:index"] == ""
    assert store.state["git_head"] == "f" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["one", "edge_one"])
@pytest.mark.parametrize("terminal", [False, True])
async def test_cli_graph_errors_count_and_only_unfinished_work_retries(
    monkeypatch, callback, terminal
):
    repo = _Repo()
    run = _run(repo)
    monkeypatch.setattr(
        ingest,
        "ingest_file",
        AsyncMock(
            return_value=FileIngestStats(
                path=PATH, error="edges: ValueError", parse_terminal=terminal
            )
        ),
    )
    await getattr(run, callback)(repo, PATH, b"code")
    counters = run.counters if callback == "one" else run.edges
    assert counters["errors"] == 1 and counters["files"] == 0
    assert bool(code_backfill.write_failed(counters)) == (not terminal)


@pytest.mark.asyncio
async def test_cli_failed_chunk_batch_does_not_advance_cursor(monkeypatch):
    from tests.unit.test_code_ingest_errors import _StubRepo

    repo = _StubRepo()
    repo.set_state = AsyncMock()
    run = _run(repo)
    run.denylist = None
    run.embedder = None

    def fail(*args, **kwargs):
        raise RecursionError("chunks unavailable")

    async def batch(_repo, _org, _ns, paths, **kwargs):
        for path in paths:
            await kwargs["one"](repo, path, b"int f() { return 1; }\n")
        return ""

    monkeypatch.setattr(ingest_chunks, "_chunks_for", fail)
    monkeypatch.setattr(code_backfill, "_held_batch", batch)
    counters = code_backfill.index_counters()
    assert await code_backfill._index_phase(
        run,
        ["src/a.cpp"],
        [(0, ["src/a.cpp"])],
        None,
        counters=counters,
        cursor_key="backfill_cursor:index",
        started=0,
    )
    repo.set_state.assert_not_called()
    assert counters["errors"] == 1 and counters["files"] == 0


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
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is None
    assert repo.inserted["code_files"][-1]["blob_sha"] == "0" * 40
    assert PATH in capsys.readouterr().err
    repo.fail = ""
    await code_backfill._retire_gone(run, [], counters)
    assert counters["errors"] == 1 and counters["retired"] == 1
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is not None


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
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is None
    assert repo.inserted["code_files"][-1]["blob_sha"] == "0" * 40


def test_cli_successful_policy_and_size_skips_remain_successful():
    counters = code_backfill.index_counters()
    code_backfill._count_record(counters, FileIngestStats(path=PATH, excluded="excluded: path"))
    code_backfill._count_record(counters, FileIngestStats(path=PATH, error="skipped: size"))
    assert counters["errors"] == 0 and counters["excluded"] == 1 and counters["files"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["record", "one", "edge_one"])
async def test_cli_generated_size_record_is_terminal(callback, monkeypatch):
    repo = _Repo()
    stats = await ingest.record_oversize(
        repo,
        "o",
        "n",
        path=PATH,
        too_large=BlobTooLarge(PATH, 100, "b" * 40, 10, b"// @generated\n"),
        commit_sha="a" * 40,
        embedding_model="m",
        denylist=Denylist(patterns=(), exclude_generated=True),
    )
    # A generated declaration is retained even when its full source cannot be read.
    assert stats.excluded and stats.error.startswith("skipped:") and repo.inserted["code_files"]
    run = _run(repo)
    if callback == "record":
        code_backfill._count_record(run.counters, stats)
    else:
        monkeypatch.setattr(ingest, "ingest_file", AsyncMock(return_value=stats))
        await getattr(run, callback)(repo, PATH, b"code")
    counters = run.edges if callback == "edge_one" else run.counters
    assert counters["errors"] == 0 and counters.get("excluded", 0) == 1
    assert not code_backfill.write_failed(counters)


def test_unavailable_second_pass_blob_keeps_work_owed_until_recovery(monkeypatch, tmp_path):
    from server.code.app.index import gitrepo
    from server.settings import settings
    from tests.unit.test_cli_backfill_second_pass import _harness
    from tests.unit.test_code_ingest_errors import _StubRepo

    path = "src/a.py"
    second = code_backfill._second_edge_pass
    store, _plan = _harness(monkeypatch, tmp_path, [path])
    backing = _StubRepo()
    for name in (
        "live_edges_for_path",
        "live_symbols_for_path",
        "live_call_guards_for_path",
        "live_call_misses_for_path",
        "name_candidates",
        "insert_rows",
    ):
        monkeypatch.setattr(store, name, getattr(backing, name), raising=False)
    monkeypatch.setattr(store, "live_paths_for_lang", AsyncMock(return_value=[path]), raising=False)
    monkeypatch.setattr(store, "inherits_written_since", AsyncMock(return_value=[]), raising=False)
    monkeypatch.setattr(settings, "code_ingest_round_files", 0)
    unavailable = True
    seen = []
    real_one = code_backfill._Run.edge_one

    async def show(*args, **kwargs):
        return None if unavailable else b"def f(): pass\n"

    async def git(*args, **kwargs):
        return f"100644 blob {'b' * 40}\t{path}\0"

    async def one(self, reads, name, source):
        seen.append(name)
        await real_one(self, reads, name, source)

    monkeypatch.setattr(gitrepo, "show_file", show)
    monkeypatch.setattr(gitrepo, "_git", git)
    monkeypatch.setattr(code_backfill, "_second_edge_pass", second)
    monkeypatch.setattr(code_backfill._Run, "edge_one", one)
    store.state.update(
        {"backfill_cursor:index": "1", "backfill_edges_owed:index": "first-backfill"}
    )
    with pytest.raises(gitrepo.GitError):
        _backfill()
    assert store.state["backfill_edges_owed:index"] == "first-backfill"
    assert store.state["backfill_cursor:index"] == "1"
    assert "git_head" not in store.state
    unavailable = False
    assert _backfill() == 0
    assert seen == [path]
    assert store.state["backfill_edges_owed:index"] == ""
    assert store.state["git_head"] == "f" * 40


@pytest.mark.asyncio
async def test_unavailable_index_blob_retries_before_success(monkeypatch):
    from server.code.app.index import gitrepo

    run = _run(_Repo())
    monkeypatch.setattr(gitrepo, "show_file", AsyncMock(return_value=None))
    monkeypatch.setattr(
        gitrepo, "_git", AsyncMock(return_value=f"100644 blob {'b' * 40}\t{PATH}\0")
    )
    with pytest.raises(gitrepo.GitError):
        await run.source(PATH)
    monkeypatch.setattr(gitrepo, "show_file", AsyncMock(return_value=b"code"))
    assert await run.source(PATH) == (PATH, b"code")
    assert not code_backfill.write_failed(run.counters)


@pytest.mark.asyncio
@pytest.mark.parametrize("capped", [False, True])
async def test_generated_size_record_advances_real_index_batch(monkeypatch, capped):
    import time

    from server.code.app.index import gitrepo
    from server.settings import settings
    from tests.unit.test_code_ingest_errors import _StubRepo

    repo = _StubRepo()
    repo.set_state = AsyncMock()
    run = _run(repo)
    run.embedder = None
    run.denylist = Denylist(exclude_generated=True)
    path = "lib/x.go"
    source = b"// Code generated by test. DO NOT EDIT.\n" + b"x" * 500
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 100)
    monkeypatch.setattr(settings, "code_ingest_round_files", 0)
    monkeypatch.setattr(
        gitrepo,
        "show_file",
        AsyncMock(
            side_effect=BlobTooLarge(path, len(source), "b" * 40, 100, source) if capped else None,
            return_value=source,
        ),
    )
    counters = code_backfill.index_counters()
    assert not await code_backfill._index_phase(
        run,
        [path],
        [(0, [path])],
        None,
        counters=counters,
        cursor_key="backfill_cursor:index",
        started=time.monotonic(),
    )
    assert counters["errors"] == 0 and counters["excluded"] == 1
    assert repo.file_rows()[0]["index_error"].startswith("skipped:")
    repo.set_state.assert_awaited_once_with("o", "n", "backfill_cursor:index", "1")


@pytest.mark.asyncio
@pytest.mark.parametrize("oversize", [False, True])
async def test_second_pass_absence_and_written_size_verdict_remain_terminal(monkeypatch, oversize):
    from server.code.app.index import gitrepo

    monkeypatch.setattr(
        gitrepo,
        "show_file",
        AsyncMock(
            side_effect=BlobTooLarge(PATH, 100, "b" * 40, 10, b"code") if oversize else None,
            return_value=None,
        ),
    )
    monkeypatch.setattr(gitrepo, "_git", AsyncMock(return_value=""))
    source = code_backfill._edge_source("", "a" * 40, asyncio.Semaphore(1))
    assert await source(PATH) == (PATH, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["guards", "misses"])
async def test_reconcile_counts_only_successful_deleted_file_cleanup(failure, monkeypatch):
    repo = _Repo(fail=failure)
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder", lambda: SimpleNamespace(model_name="m")
    )
    cfg = repo_config(org="o", namespace="n")
    assert await ingest_pass._tombstone_gone(repo, cfg, [PATH]) == []
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is None
    assert repo.inserted["code_files"][-1]["blob_sha"] == "0" * 40
    repo.fail = ""
    (retried,) = await ingest_pass._tombstone_gone(repo, cfg, [PATH])
    assert not retried.error
    assert repo.inserted["code_files"][-1]["tombstoned_at"] is not None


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
    assert "git_head" not in store.state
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
        assert repo.inserted["code_files"][-1]["tombstoned_at"] is None
        assert repo.inserted["code_files"][-1]["blob_sha"] == "0" * 40
    else:
        assert repo.inserted["code_files"][-1]["tombstoned_at"] is not None
